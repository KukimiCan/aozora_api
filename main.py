"""Random, anonymous introductions from Aozora Bunko (Python 3.11+)."""

import asyncio
import csv
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import random
import re
from typing import Annotated
from urllib.parse import urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, NavigableString, Tag
import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

VERSION = "1.4.0"
CACHE_SIZE = 20
MAX_BATCH_SIZE = 5
REQUEST_DEADLINE = 8.0
MAX_ATTEMPTS = 8
LIVE_FETCHES = 4
MAX_HTML_BYTES = 2_000_000
INTRO_CHARS = 1001
INTRO_HTML_CHARS = 40_000
CSV_PATH = Path(os.getenv("AOZORA_CSV_PATH", Path(__file__).with_name("list_person_all_extended.csv")))
BLOCK_TAGS = {"div", "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr"}
Ruby = tuple[int, int, str]  # start and length in characters of the text, reading
logger = logging.getLogger(__name__)


class SearchResult(BaseModel):
    name: str
    author: str
    content: str
    url: str
    ruby: list[Ruby] | None = None


class HealthResponse(BaseModel):
    status: str
    timestamp: datetime
    version: str
    ready: bool
    cached: int
    catalog_size: int


@dataclass(frozen=True)
class Candidate:
    name: str
    author: str
    url: str


def canonical_url(value: str) -> str | None:
    try:
        parts = urlsplit(urljoin("https://www.aozora.gr.jp/", value.strip()))
        if (parts.scheme not in {"http", "https"}
                or parts.hostname not in {"aozora.gr.jp", "www.aozora.gr.jp"}
                or parts.username or parts.password or parts.port):
            return None
        return urlunsplit(("https", "www.aozora.gr.jp", parts.path, "", ""))
    except ValueError:
        return None


def load_catalog(path: Path) -> list[Candidate]:
    columns = ["作品名", "作品著作権フラグ", "姓", "名", "XHTML/HTMLファイルURL"]
    try:
        with path.open(encoding="cp932", newline="") as file:
            reader = csv.DictReader(file, restval="")
            if missing := set(columns) - set(reader.fieldnames or []):
                raise ValueError(f"missing columns: {sorted(missing)}")
            rows = [{column: row[column] for column in columns} for row in reader]
    except (OSError, ValueError, csv.Error) as error:
        logger.error("Cannot load Aozora catalog: %s", error)
        return []
    works: dict[str, Candidate] = {}
    for row in rows:
        if row["作品著作権フラグ"].strip() != "なし" or not row["作品名"].strip() or not row["XHTML/HTMLファイルURL"].strip():
            continue
        url = canonical_url(row["XHTML/HTMLファイルURL"])
        if url:
            # The extended CSV can contain several contributors for one work.
            author = " ".join(part.strip() for part in [row["姓"], row["名"]] if part.strip())
            works.setdefault(url, Candidate(row["作品名"].strip(), author, url))
    return list(works.values())


@dataclass(frozen=True)
class Intro:
    content: str  # without readings, in the shape every client has always received
    text: str     # line breaks as in the book; the positions in `ruby` refer to it
    ruby: list[Ruby]


@dataclass(frozen=True)
class Novel(Candidate):
    intro: Intro


def cut_ruby(ruby: list[Ruby], length: int) -> list[Ruby]:
    return [item for item in ruby if item[0] + item[1] <= length]


def extract_intro(html: str) -> Intro | None:
    # Parsing a whole novel blocks the event loop for seconds, and only its
    # opening is used. Parse everything only if the opening was not enough.
    start = html.find('class="main_text"')
    end = start + INTRO_HTML_CHARS
    intro = None
    if start >= 0 and len(html) > end:
        intro = extract_text(html[:end])
        # The margin keeps markup cut in half at the end out of the result.
        if intro and min(len(intro.content), len(intro.text)) < INTRO_CHARS + 200:
            intro = None
    intro = intro or extract_text(html)
    return intro and Intro(intro.content[:INTRO_CHARS], intro.text[:INTRO_CHARS], cut_ruby(intro.ruby, INTRO_CHARS))


def extract_text(html: str) -> Intro | None:
    soup = BeautifulSoup(html, "lxml")
    main = soup.find("div", class_="main_text")
    if main is None:
        return None
    text, ruby = read_lines(main)
    for tag in main.find_all(["rt", "rp", "script", "style"]):
        tag.decompose()
    for tag in main.find_all("br"):
        tag.replace_with("\n")
    # Preserve Japanese paragraph indentation, but remove markup-only blank lines.
    content = "\n".join(line.rstrip() for line in main.get_text().splitlines())
    content = re.sub(r"\n{3,}", "\n\n", content).strip(" \t\r\n")
    return Intro(content, text, ruby) if content and text else None


def gaiji(alt: str) -> str:
    """A character outside Shift_JIS is an image; its alt text holds the JIS X 0213 or Unicode number."""
    try:
        if match := re.search(r"U\+([0-9A-Fa-f]{4,6})", alt):
            return chr(int(match[1], 16))
        if match := re.search(r"(?<![\d-])([12])-(\d{1,2})-(\d{1,2})(?![\d-])", alt):
            plane, row, cell = map(int, match.groups())
            return (b"\x8f" * (plane - 1) + bytes([0xA0 + row, 0xA0 + cell])).decode("euc_jis_2004")
    except ValueError:
        pass
    return "〓"  # the printer's mark for a missing character


def read_lines(main: Tag) -> tuple[str, list[Ruby]]:
    """Text as a browser breaks it: only <br> and blocks start a line, and one blank line at most is kept."""
    out: list[str] = []
    ruby: list[Ruby] = []

    def new_line():
        while out and out[-1] != "\n" and out[-1].isspace():
            out.pop()
        if out and out[-2:] != ["\n", "\n"]:
            out.append("\n")

    def walk(node: Tag):
        for child in node.children:
            if type(child) is NavigableString:
                line = re.sub(r"[\r\n]+", "", child)
                out.extend(line if out else line.lstrip(" \t"))
            elif not isinstance(child, Tag) or child.name in {"rt", "rp", "script", "style"}:
                continue
            elif "notes" in child.get("class", []):
                # Editors' notes are not part of the book, but "※" before one stands for a character.
                if out and out[-1] == "※":
                    out[-1:] = gaiji(child.get_text())
            elif child.name == "br":
                new_line()
            elif child.name == "img":
                if "gaiji" in child.get("class", []):
                    out.extend(gaiji(child.get("alt", "")))
            elif child.name == "ruby":
                start = len(out)
                walk(child)
                reading = "".join(rt.get_text() for rt in child.find_all("rt")).strip()
                base = out[start:]
                if reading and base and "\n" not in base:
                    ruby.append((start, len(base), reading))
            elif child.name in BLOCK_TAGS:
                if out and out[-1] != "\n":
                    new_line()
                walk(child)
                if out and out[-1] != "\n":
                    new_line()
            else:
                walk(child)

    walk(main)
    return "".join(out).rstrip(), ruby


class NovelService:
    def __init__(self, candidates: list[Candidate], client: httpx.AsyncClient):
        self.candidates = candidates
        self.client = client
        self.cache: deque[Novel] = deque(maxlen=CACHE_SIZE)
        self.lock = asyncio.Lock()
        self.slots = asyncio.Semaphore(LIVE_FETCHES + 1)  # one more for the background refill
        self.failure_until = 0.0

    async def fetch_candidate(self, candidate: Candidate) -> Novel | None:
        try:
            async with self.slots:
                url = candidate.url
                # Validate every redirect; never follow to a different website.
                for _ in range(3):
                    async with self.client.stream("GET", url, follow_redirects=False) as response:
                        if response.is_redirect:
                            destination = canonical_url(urljoin(url, response.headers.get("location", "")))
                            if not destination or destination == url:
                                return None
                            url = destination
                            continue
                        response.raise_for_status()
                        chunks = bytearray()
                        async for chunk in response.aiter_bytes():
                            chunks.extend(chunk)
                            if len(chunks) > MAX_HTML_BYTES:
                                return None
                        # Aozora XHTML is Shift_JIS; cp932 includes its Windows extensions.
                        intro = extract_intro(chunks.decode("cp932", errors="replace"))
                        if intro:
                            return Novel(candidate.name, candidate.author, candidate.url, intro)
                        return None
        except (httpx.HTTPError, ValueError) as error:
            logger.warning("Aozora fetch failed: %s", type(error).__name__)
        return None

    async def take(self, count: int) -> list[Novel]:
        if not self.candidates:
            return []
        result: list[Novel] = []
        seen: set[str] = set()
        # Popping cached records has no await and is atomic on this event loop.
        # A slow background fetch must not delay already cached works.
        while self.cache and len(result) < count:
            novel = self.cache.popleft()
            if novel.url not in seen:
                result.append(novel)
                seen.add(novel.url)
        if len(result) == count:
            return result
        try:
            # Includes lock/semaphore waits, redirects and all retry rounds.
            async with asyncio.timeout(REQUEST_DEADLINE):
                async with self.lock:
                    while self.cache and len(result) < count:
                        novel = self.cache.popleft()
                        if novel.url not in seen:
                            result.append(novel)
                            seen.add(novel.url)
                    if len(result) == count or asyncio.get_running_loop().time() < self.failure_until:
                        return result
                    candidates = random.sample(self.candidates, min(MAX_ATTEMPTS, len(self.candidates)))
                    candidates = [candidate for candidate in candidates if candidate.url not in seen]
                    while candidates and len(result) < count:
                        width = min(LIVE_FETCHES, count - len(result), len(candidates))
                        group, candidates = candidates[:width], candidates[width:]
                        fetched = await asyncio.gather(*(self.fetch_candidate(candidate) for candidate in group))
                        for novel in fetched:
                            if novel and novel.url not in seen:
                                seen.add(novel.url)
                                result.append(novel)
                    if not result:
                        self.failure_until = asyncio.get_running_loop().time() + 5
        except TimeoutError:
            self.failure_until = asyncio.get_running_loop().time() + 5
        return result

    async def replenish(self):
        while True:
            # Never share the lock or the failure cooldown with live requests: a
            # serverless instance is frozen between requests, so this fetch can
            # stall or time out for reasons a visitor should not wait for.
            pause = 1
            if self.candidates and len(self.cache) < min(CACHE_SIZE, len(self.candidates)):
                cached = {novel.url for novel in self.cache}
                choices = [candidate for candidate in self.candidates if candidate.url not in cached]
                novel = None
                if choices:
                    with suppress(TimeoutError):
                        async with asyncio.timeout(REQUEST_DEADLINE):
                            novel = await self.fetch_candidate(random.choice(choices))
                if novel:
                    self.cache.append(novel)
                else:
                    pause = 5
            await asyncio.sleep(pause)


@asynccontextmanager
async def lifespan(app: FastAPI):
    candidates = await asyncio.to_thread(load_catalog, CSV_PATH)
    async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=3), limits=httpx.Limits(max_connections=LIVE_FETCHES + 1)) as client:
        service = NovelService(candidates, client)
        app.state.novels = service
        task = asyncio.create_task(service.replenish())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Aozora Caching API", version=VERSION, lifespan=lifespan)
origins = ["http://localhost:3000", *os.getenv("FRONTEND_URL", "").split(",")]
app.add_middleware(CORSMiddleware, allow_origins=[origin.strip().rstrip("/") for origin in origins if origin.strip()],
                   allow_credentials=False, allow_methods=["GET"], allow_headers=["*"])


def service_for(request: Request) -> NovelService:
    return request.app.state.novels


@app.get("/", response_model=HealthResponse, summary="プロセスの稼働状態")
def health_check(request: Request):
    service = service_for(request)
    return HealthResponse(status="healthy", timestamp=datetime.now(timezone.utc), version=VERSION,
                          ready=bool(service.candidates), cached=len(service.cache), catalog_size=len(service.candidates))


@app.get("/ready", summary="作品カタログの読み込み状態")
def readiness(request: Request):
    if not service_for(request).candidates:
        raise HTTPException(503, "作品カタログを読み込めませんでした。")
    return {"ready": True}


def excerpt(novel: Novel, num_chars: int, ruby: bool) -> SearchResult:
    source = novel.intro.text if ruby else novel.intro.content
    text = source[:num_chars] + ("…" if len(source) > num_chars else "")
    return SearchResult(name=novel.name, author=novel.author, content=text, url=novel.url,
                        ruby=cut_ruby(novel.intro.ruby, num_chars) if ruby else None)


async def get_novels(request: Request, count: int, num_chars: int, ruby: bool) -> list[SearchResult]:
    novels = await service_for(request).take(count)
    if not novels:
        raise HTTPException(503, "作品を取得できませんでした。少し待ってから再試行してください。", headers={"Retry-After": "5"})
    return [excerpt(novel, num_chars, ruby) for novel in novels]


WithRuby = Annotated[bool, Query(description="ふりがなの位置と、原文どおりの改行を返す")]


@app.get("/search", response_model=SearchResult, response_model_exclude_none=True, summary="ランダムな作品の冒頭を取得")
async def get_cached_novel_intro(request: Request, num_chars: int = Query(200, gt=0, le=1000), ruby: WithRuby = False):
    return (await get_novels(request, 1, num_chars, ruby))[0]


@app.get("/search/batch", response_model=list[SearchResult], response_model_exclude_none=True,
         summary="重複のない冒頭を最大5件取得")
async def get_cached_novel_batch(request: Request, count: int = Query(3, ge=1, le=MAX_BATCH_SIZE),
                                 num_chars: int = Query(200, gt=0, le=1000), ruby: WithRuby = False):
    # A partial batch is useful immediately; never discard it just because a later fetch failed.
    return await get_novels(request, count, num_chars, ruby)
