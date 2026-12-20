"""The pages a wiki host serves: plain text files in data/wiki/<host name>/, one
file per page. The first line is the title, the rest the text; [[name]] in the
text links to the page in name.txt, and a line of its own with {{name}} shows
the picture name.png (or .jpg, .jpeg) from the same folder."""

import re
from dataclasses import dataclass
from pathlib import Path

from horus.paths import WIKI_DIR

START_PAGE = "index"
LINK = re.compile(r"\[\[([a-z0-9_-]+)\]\]")
IMAGE = re.compile(r"\{\{([a-z0-9_-]+)\}\}")
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")  # the first one a wiki has wins


@dataclass(frozen=True)
class Page:
    name: str   # the file name without .txt -- what links point to
    title: str
    text: str   # everything below the title line

    @property
    def links(self) -> tuple[str, ...]:
        """The pages this one links to, in order of appearance, without repeats --
        a name may belong to no page."""
        return tuple(dict.fromkeys(LINK.findall(self.text)))


def _folder(host_name: str) -> Path | None:
    """The folder of the wiki of `host_name` -- None if it has none."""
    folder = WIKI_DIR / host_name
    is_folder_name = Path(host_name).name == host_name and host_name not in ("", "..")  # nothing outside WIKI_DIR
    return folder if is_folder_name and folder.is_dir() else None


def image_path(host_name: str, name: str) -> Path | None:
    """The file of the picture `name` ({{name}} on a page) -- None if the wiki has none."""
    folder = _folder(host_name)
    if folder is None or not IMAGE.fullmatch("{{" + name + "}}"):
        return None
    return next((path for path in (folder / f"{name}{suffix}" for suffix in IMAGE_SUFFIXES) if path.is_file()), None)


def load_pages(host_name: str) -> dict[str, Page]:
    """Every page the wiki of `host_name` has, by name -- none if it has no wiki."""
    folder = _folder(host_name)
    if folder is None:
        return {}
    pages = {}
    for path in sorted(folder.glob("*.txt")):
        if not path.is_file():  # a folder named like a page
            continue
        title, _, text = path.read_text(encoding="utf-8").partition("\n")
        pages[path.stem] = Page(name=path.stem, title=title.strip() or path.stem, text=text.strip("\n"))
    return pages


def search(pages: dict[str, Page], query: str) -> list[Page]:
    """The pages whose title or text contains `query`, ignoring case, by title."""
    needle = query.strip().lower()
    if not needle:
        return []
    found = [page for page in pages.values() if needle in f"{page.title}\n{page.text}".lower()]
    return sorted(found, key=lambda page: page.title.lower())

def ordered(pages: dict[str, Page]) -> list[Page]:
    """The pages as a list shows them: the start page first, then by title."""
    rest = sorted((page for page in pages.values() if page.name != START_PAGE), key=lambda page: page.title.lower())
    return ([pages[START_PAGE]] if START_PAGE in pages else []) + rest