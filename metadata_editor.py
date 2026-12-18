import io
import os
import zipfile
import xml.etree.ElementTree as ET

# Every writer below rebuilds the book beside it and swaps it in through
# atomic_io (temp_path_for / commit): a kill mid-rewrite leaves the old book,
# never a half-copied one, and the original's permission bits are kept
# (os.replace carries the TEMP's mode; on device `-rw-rw----` became
# `-rw-------` when the temp came from mkstemp).
import atomic_io

# Make sure we use pypdf if available
try:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import BooleanObject, NameObject
    HAS_PYPDF = True
except ImportError:
    HAS_PYPDF = False

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# ---------------------------------------------------------
# Lost-update guard
# ---------------------------------------------------------
# An edit copies the whole book, so saving over a book that a download replaced
# meanwhile would bring back the old one without its new chapters, while the
# ledger still lists them as downloaded. The app's folder lease (aio_core/ops.py
# _lease) keeps its own downloads away; this guard also covers writers that know
# nothing of leases (aio-dl.py from a command line). A check instead of a lock:
# the engine can run for an hour, and only the instant of the swap matters.

_EDIT_ATTEMPTS = 3


class _ChangedWhileEditing(Exception):
    """The book is not the one this edit read; nothing was written."""


def _stamp(path: str) -> tuple:
    st = os.stat(path)
    return st.st_size, st.st_mtime_ns, st.st_ino


def _swap_in(temp_path: str, path: str, seen: tuple, in_place: bool = True) -> None:
    """Commit an edit of the book whose _stamp was `seen` BEFORE it was read."""
    if _stamp(path) != seen:
        raise _ChangedWhileEditing(path)
    atomic_io.commit(temp_path, path, in_place=in_place)


# ---------------------------------------------------------
# Field value normalization
# ---------------------------------------------------------
# EVERY writer below funnels its incoming value through _as_text, because the
# callers legitimately disagree about the shape of a multi-value field.
# LibraryTab.jsx's MetadataEditorPanel (desktop and Android) splits
# "Writers"/"Pencillers"/"Genres" on commas and sends them as JSON ARRAYS; a
# payload piped to metadata_cli by hand can carry either. Everything on disk is a single delimited
# string (ComicInfo <Writer>, OPF dc:creator, PDF /Author), so a list has to
# collapse somewhere — and collapsing it here, once, is what keeps the three
# format writers from each inventing their own rule.
#
# This was a live bug, not a hypothetical: the setters called `value.strip()`
# directly, so a list raised AttributeError and every desktop metadata save that
# touched those three fields failed outright.

def _as_text(value) -> str:
    """One field's value as the single string every container format stores.

    Lists join with ", " (matching how the UI splits them back apart), None
    becomes empty — which the setters read as "remove this element" — and
    anything else is stringified rather than rejected.
    """
    if value is None:
        return ""
    if isinstance(value, (list, tuple, set)):
        return ", ".join(part for part in (_as_text(item).strip() for item in value) if part)
    return str(value)


# ---------------------------------------------------------
# ComicInfo (CBZ) XML element helpers
# ---------------------------------------------------------
# Shared by read_cbz_metadata (get) and update_cbz_metadata (set) so the
# find/read and find-or-create/remove logic lives in one place. Behavior is
# identical to the former nested get_text/set_text closures; grep _xml_get /
# _xml_set for call sites.

def _xml_get(root, tag: str) -> str:
    el = root.find(tag)
    return el.text if el is not None and el.text else ""


def _xml_set(root, tag: str, value):
    el = root.find(tag)
    text = _as_text(value).strip()
    if text:
        if el is None:
            el = ET.SubElement(root, tag)
        el.text = text
    elif el is not None:
        # An explicitly-blanked field REMOVES the element rather than writing an
        # empty one — readers treat a present-but-empty tag as a real value.
        root.remove(el)


# ---------------------------------------------------------
# CBZ Handle
# ---------------------------------------------------------

def read_cbz_metadata(path: str) -> dict:
    meta = {}
    try:
        with zipfile.ZipFile(path, 'r') as zf:
            if "ComicInfo.xml" in zf.namelist():
                xml_data = zf.read("ComicInfo.xml")
                root = ET.fromstring(xml_data)

                meta["title"] = _xml_get(root, "Title")
                meta["synopsis"] = _xml_get(root, "Summary")
                meta["writers"] = _xml_get(root, "Writer")
                meta["pencillers"] = _xml_get(root, "Penciller")
                meta["genres"] = _xml_get(root, "Genre")
                meta["publisher"] = _xml_get(root, "Publisher")
    except Exception:
        pass
    return meta

def update_cbz_metadata(path: str, data: dict, cover_path: str = None):
    seen = _stamp(path)
    temp_path = atomic_io.temp_path_for(path)
    
    try:
        with zipfile.ZipFile(path, 'r') as zin, zipfile.ZipFile(temp_path, 'w', zipfile.ZIP_DEFLATED) as zout:
            comic_info_found = False
            for item in zin.infolist():
                if item.filename.lower() == "comicinfo.xml":
                    comic_info_found = True
                    xml_data = zin.read(item.filename)
                    try:
                        root = ET.fromstring(xml_data)
                    except Exception:
                        root = ET.Element("ComicInfo")
                else:
                    if cover_path and item.filename.startswith("0000_cover"):
                        continue  # skip old cover if we are replacing it
                    zout.writestr(item, zin.read(item.filename))
            
            if not comic_info_found:
                # Create a new root if it didn't exist
                root = ET.Element("ComicInfo", {
                    "xmlns:xsd": "http://www.w3.org/2001/XMLSchema", 
                    "xmlns:xsi": "http://www.w3.org/2001/XMLSchema-instance"
                })
            
            if "title" in data: _xml_set(root, "Title", data["title"])
            if "title" in data: _xml_set(root, "Series", data["title"])
            if "synopsis" in data: _xml_set(root, "Summary", data["synopsis"])
            if "writers" in data: _xml_set(root, "Writer", data["writers"])
            if "pencillers" in data: _xml_set(root, "Penciller", data["pencillers"])
            if "genres" in data: _xml_set(root, "Genre", data["genres"])
            if "publisher" in data: _xml_set(root, "Publisher", data["publisher"])

            xml_str = ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")
            zout.writestr("ComicInfo.xml", xml_str)

            if cover_path and os.path.exists(cover_path):
                ext = os.path.splitext(cover_path)[1]
                zout.write(cover_path, f"0000_cover{ext}")
                
        _swap_in(temp_path, path, seen)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise e

# ---------------------------------------------------------
# EPUB Handle
# ---------------------------------------------------------

def _find_epub_opf(zin: zipfile.ZipFile) -> str:
    try:
        container = zin.read("META-INF/container.xml")
        root = ET.fromstring(container)
        ns = {"ns": "urn:oasis:names:tc:opendocument:xmlns:container"}
        rootfile = root.find(".//ns:rootfile", ns)
        if rootfile is not None:
            return rootfile.attrib.get("full-path", "EPUB/content.opf")
    except Exception:
        pass
    return "EPUB/content.opf"

def read_epub_metadata(path: str) -> dict:
    meta = {}
    try:
        with zipfile.ZipFile(path, 'r') as zf:
            opf_path = _find_epub_opf(zf)
            if opf_path in zf.namelist():
                opf_data = zf.read(opf_path)
                root = ET.fromstring(opf_data)
                
                ns = {
                    "opf": "http://www.idpf.org/2007/opf",
                    "dc": "http://purl.org/dc/elements/1.1/"
                }
                
                metadata = root.find("opf:metadata", ns)
                if metadata is not None:
                    title_el = metadata.find("dc:title", ns)
                    desc_el = metadata.find("dc:description", ns)
                    creator_el = metadata.findall("dc:creator", ns)
                    subj_el = metadata.findall("dc:subject", ns)
                    pub_el = metadata.find("dc:publisher", ns)
                    
                    if title_el is not None: meta["title"] = title_el.text
                    if desc_el is not None: meta["synopsis"] = desc_el.text
                    if creator_el: meta["writers"] = ", ".join([c.text for c in creator_el if c.text])
                    if subj_el: meta["genres"] = ", ".join([s.text for s in subj_el if s.text])
                    if pub_el is not None: meta["publisher"] = pub_el.text

    except Exception:
        pass
    return meta

def _is_novel_book(path: str) -> bool:
    """One of novels/epub.py's books (grep MANIFEST there)."""
    try:
        with zipfile.ZipFile(path) as zf:
            return "META-INF/aio-novel.json" in zf.namelist()
    except (OSError, zipfile.BadZipFile):
        return False


def update_epub_metadata(path: str, data: dict, cover_path: str = None):
    """A novel's book is the only copy of its text and an update rewrites it whole,
    so an edit of one takes the lock the update takes, and never falls back to
    writing into a book that is held open."""
    if not _is_novel_book(path):
        return _rewrite_epub(path, data, cover_path)
    from novels.epub import is_generated_title
    from novels.locks import book_lock

    # "Apply to all" fills every book's form from one of them: "X - Part 003" must
    # not become the title of the other parts, which would keep it as the user's.
    if "title" in data and is_generated_title(path, _as_text(data["title"]).strip()):
        data = {k: v for k, v in data.items() if k != "title"}
    with book_lock(os.path.dirname(os.path.abspath(path))):
        return _rewrite_epub(path, data, cover_path, in_place=False)


def _rewrite_epub(path: str, data: dict, cover_path: str = None, in_place: bool = True):
    seen = _stamp(path)
    temp_path = atomic_io.temp_path_for(path)
    
    try:
        with zipfile.ZipFile(path, 'r') as zin, zipfile.ZipFile(temp_path, 'w', zipfile.ZIP_DEFLATED) as zout:
            opf_path = _find_epub_opf(zin)
            
            for item in zin.infolist():
                if item.filename == "mimetype":
                    # Must be uncompressed
                    zout.writestr(item, zin.read(item.filename), compress_type=zipfile.ZIP_STORED)
                elif item.filename == opf_path:
                    opf_data = zin.read(item.filename)
                    
                    # Instead of full ElementTree parsing which might destroy exact namespace prefixes,
                    # we will do some basic replacements or register namespaces if needed.
                    # Since rewriting OPF perfectly with ET can be tricky due to namespaces, let's use ET properly.
                    ET.register_namespace("", "http://www.idpf.org/2007/opf")
                    ET.register_namespace("dc", "http://purl.org/dc/elements/1.1/")
                    ET.register_namespace("opf", "http://www.idpf.org/2007/opf")
                    
                    try:
                        root = ET.fromstring(opf_data)
                        ns = {
                            "opf": "http://www.idpf.org/2007/opf",
                            "dc": "http://purl.org/dc/elements/1.1/"
                        }
                        metadata_node = root.find("opf:metadata", ns)
                        if metadata_node is not None:
                            # Helper to update
                            def update_tag(tag_name, tag_ns_prefix, tag_ns_url, new_val):
                                # remove old
                                for e in metadata_node.findall(f"{tag_ns_prefix}:{tag_name}", ns):
                                    metadata_node.remove(e)
                                # Same list-tolerance as the CBZ path; see _as_text.
                                text = _as_text(new_val).strip()
                                if text:
                                    el = ET.SubElement(metadata_node, f"{{{tag_ns_url}}}{tag_name}")
                                    el.text = text

                            if "title" in data:
                                update_tag("title", "dc", "http://purl.org/dc/elements/1.1/", data["title"])
                            if "synopsis" in data:
                                update_tag("description", "dc", "http://purl.org/dc/elements/1.1/", data["synopsis"])
                            if "writers" in data:
                                update_tag("creator", "dc", "http://purl.org/dc/elements/1.1/", data["writers"])
                            if "genres" in data:
                                update_tag("subject", "dc", "http://purl.org/dc/elements/1.1/", data["genres"])
                            if "publisher" in data:
                                update_tag("publisher", "dc", "http://purl.org/dc/elements/1.1/", data["publisher"])

                        xml_str = ET.tostring(root, encoding="utf-8", xml_declaration=True).decode("utf-8")
                        zout.writestr(item.filename, xml_str)
                    except Exception as e:
                        # Fallback if parsing fails
                        zout.writestr(item, zin.read(item.filename))
                        
                elif cover_path and item.filename == "EPUB/images/cover.jpg":
                    # skip
                    pass
                else:
                    zout.writestr(item, zin.read(item.filename))
            
            if cover_path and os.path.exists(cover_path):
                # We expect the EPUB usually holds images/cover.jpg
                zout.write(cover_path, "EPUB/images/cover.jpg")
                
        _swap_in(temp_path, path, seen, in_place)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise e

# ---------------------------------------------------------
# PDF Handle
# ---------------------------------------------------------

# Document-info keys. PDF defines none for a publisher or an artist, so those two
# are ours, prefixed like _PDF_COVER_KEY.
#
# Genres are written twice. /Keywords is the standard entry other apps show, but
# any producer may have put unrelated words there, so it cannot be read back as
# genres. _PDF_GENRES_KEY holds exactly what this editor wrote: it is what the
# editor reads, and how _pdf_keywords tells our part of /Keywords from the rest.
_PDF_PUBLISHER_KEY = "/AIOPublisher"
_PDF_PENCILLERS_KEY = "/AIOPencillers"
_PDF_GENRES_KEY = "/AIOGenres"

# Editor field -> the entry it is read from and written to.
_PDF_FIELDS = {
    "title": "/Title",
    "writers": "/Author",
    "synopsis": "/Subject",
    "publisher": _PDF_PUBLISHER_KEY,
    "pencillers": _PDF_PENCILLERS_KEY,
    "genres": _PDF_GENRES_KEY,
}


def _pdf_info_text(info, key: str) -> str:
    """One info entry as a plain str, "" when absent or not text."""
    # [] and not .get(): only [] resolves an indirect object, which json.dumps
    # in metadata_cli.py would reject.
    value = info[key] if key in info else ""
    return str(value) if isinstance(value, (str, bytes)) else ""


def _pdf_keywords(current: str, old_genres: str, new_genres: str) -> str:
    """/Keywords after a genre edit: the file's own keywords, then the genres.

    Keywords that do not end in old_genres were changed by another app; all of
    them are kept.
    """
    own = current
    if old_genres and current == old_genres:
        own = ""
    elif old_genres and current.endswith(", " + old_genres):
        own = current[:-len(", " + old_genres)]
    return ", ".join(part for part in (own, new_genres) if part)


def read_pdf_metadata(path: str) -> dict:
    meta = {}
    if not HAS_PYPDF:
        return meta
    try:
        reader = PdfReader(path)
        pdf_meta = reader.metadata
        if pdf_meta:
            meta = {field: _pdf_info_text(pdf_meta, key) for field, key in _PDF_FIELDS.items()}
    except Exception:
        pass
    return meta

# Set on the page dictionary of a cover this editor inserted. On the page, not in
# the document info, so it follows the page through aio-dl.py merge_pdf_files.
_PDF_COVER_KEY = "/AIOCover"


def update_pdf_metadata(path: str, data: dict, cover_path: str = None):
    """Rewrite the document-info entries of the fields in data and, with
    cover_path, the cover. A blank field removes its entry; entries of fields
    not in data, and entries this editor does not know, are kept.

    Raises when the library an edit needs is missing: every caller reports a
    normal return as a successful save.

    A cover replaces page 1 only when page 1 carries _PDF_COVER_KEY; otherwise it
    is inserted before it. The downloader never puts a cover in a PDF, so an
    unmarked page 1 is a story page. The exception is a cover set by a version
    older than the mark: it stays as page 2, because a spare cover can be
    deleted and a lost page cannot.
    """
    if not HAS_PYPDF:
        raise RuntimeError("Editing a PDF needs the Python package pypdf, which is not installed.")
    if cover_path and not HAS_PIL:
        raise RuntimeError("Setting a PDF cover needs the Python package Pillow, which is not installed.")

    seen = _stamp(path)
    temp_path = atomic_io.temp_path_for(path)
    
    try:
        reader = PdfReader(path)
        writer = PdfWriter()
        
        info = reader.metadata or {}
        pdf_meta = {key: info[key] for key in info}  # [] resolves indirect objects

        # Normalized like the XML setters (see _as_text): pypdf would store a
        # list as its repr ("['A', 'B']").
        edits = {_PDF_FIELDS[field]: _as_text(data[field]).strip() for field in _PDF_FIELDS if field in data}
        if "genres" in data:
            edits["/Keywords"] = _pdf_keywords(_pdf_info_text(info, "/Keywords"),
                                               _pdf_info_text(info, _PDF_GENRES_KEY),
                                               edits[_PDF_GENRES_KEY])
        for key, text in edits.items():
            if text:
                pdf_meta[key] = text
            else:
                pdf_meta.pop(key, None)

        writer.add_metadata(pdf_meta)
        
        start_idx = 0
        
        # Inject cover as first page
        if cover_path and os.path.exists(cover_path):
            # In memory: a temp beside the picked image could overwrite, then
            # delete, a file of the user's.
            cover_pdf = io.BytesIO()
            with Image.open(cover_path) as img:
                if img.mode != "RGB":
                    img = img.convert("RGB")
                img.save(cover_pdf, "PDF", resolution=100.0)
            cover_page = writer.add_page(PdfReader(cover_pdf).pages[0])
            cover_page[NameObject(_PDF_COVER_KEY)] = BooleanObject(True)
            if len(reader.pages) > 0 and _PDF_COVER_KEY in reader.pages[0]:
                start_idx = 1

        for i in range(start_idx, len(reader.pages)):
            writer.add_page(reader.pages[i])
            
        with open(temp_path, "wb") as f:
            writer.write(f)
            
        _swap_in(temp_path, path, seen)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise e

# ---------------------------------------------------------
# Generic Router
# ---------------------------------------------------------

def read_metadata(path: str) -> dict:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".cbz":
        return read_cbz_metadata(path)
    elif ext == ".epub":
        return read_epub_metadata(path)
    elif ext == ".pdf":
        return read_pdf_metadata(path)
    return {}

def update_metadata(path: str, data: dict, cover_path: str = None):
    """Write the fields in `data` (and a cover) into the book. When the book was
    replaced during the edit, the edit is redone on the new one; a book that
    keeps changing raises, and is left as its other writer made it."""
    update = {".cbz": update_cbz_metadata, ".epub": update_epub_metadata,
              ".pdf": update_pdf_metadata}.get(os.path.splitext(path)[1].lower())
    if update is None:
        return
    for _ in range(_EDIT_ATTEMPTS):
        try:
            return update(path, data, cover_path)
        except _ChangedWhileEditing:
            continue
    raise RuntimeError("This file keeps changing, probably because a download is writing it. Try again when it is done.")
