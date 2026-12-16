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
                
        atomic_io.commit(temp_path, path)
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

def update_epub_metadata(path: str, data: dict, cover_path: str = None):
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
                
        atomic_io.commit(temp_path, path)
    except Exception as e:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise e

# ---------------------------------------------------------
# PDF Handle
# ---------------------------------------------------------

def read_pdf_metadata(path: str) -> dict:
    meta = {}
    if not HAS_PYPDF:
        return meta
    try:
        reader = PdfReader(path)
        pdf_meta = reader.metadata
        if pdf_meta:
            meta["title"] = pdf_meta.get("/Title", "")
            meta["authors"] = pdf_meta.get("/Author", "")
            meta["synopsis"] = pdf_meta.get("/Subject", "")
    except Exception:
        pass
    return meta

# Set on the page dictionary of a cover this editor inserted. On the page, not in
# the document info, so it follows the page through aio-dl.py merge_pdf_files.
_PDF_COVER_KEY = "/AIOCover"


def update_pdf_metadata(path: str, data: dict, cover_path: str = None):
    """Rewrite a PDF's title/author/subject and, with cover_path, its cover.

    A cover replaces page 1 only when page 1 carries _PDF_COVER_KEY; otherwise it
    is inserted before it. The downloader never puts a cover in a PDF, so an
    unmarked page 1 is a story page. The exception is a cover set by a version
    older than the mark: it stays as page 2, because a spare cover can be
    deleted and a lost page cannot.
    """
    if not HAS_PYPDF:
        return
        
    temp_path = atomic_io.temp_path_for(path)
    
    try:
        reader = PdfReader(path)
        writer = PdfWriter()
        
        pdf_meta = {}
        if reader.metadata:
            pdf_meta.update(reader.metadata)
            
        # pypdf writes these into the document info dictionary verbatim, so a
        # list would land as its repr ("['A', 'B']"). Normalized for the same
        # reason the XML setters are; see _as_text.
        if "title" in data: pdf_meta["/Title"] = _as_text(data["title"])
        if "writers" in data: pdf_meta["/Author"] = _as_text(data["writers"])
        if "synopsis" in data: pdf_meta["/Subject"] = _as_text(data["synopsis"])
        
        writer.add_metadata(pdf_meta)
        
        start_idx = 0
        
        # Inject cover as first page
        if cover_path and os.path.exists(cover_path) and HAS_PIL:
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
            
        atomic_io.commit(temp_path, path)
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
    ext = os.path.splitext(path)[1].lower()
    if ext == ".cbz":
        update_cbz_metadata(path, data, cover_path)
    elif ext == ".epub":
        update_epub_metadata(path, data, cover_path)
    elif ext == ".pdf":
        update_pdf_metadata(path, data, cover_path)
