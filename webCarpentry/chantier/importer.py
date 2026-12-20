"""Bulk import of Chantiers from a zip archive.

Archive layout: every folder that directly contains pictures becomes one
Chantier named after the folder. A picture whose file name (without extension)
is ``couv`` becomes the cover (``is_main``). The date of work is read from the
EXIF metadata of the pictures.
"""
import datetime
import logging
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from io import BytesIO

from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, UnidentifiedImageError

from .models import Chantier, Picture

logger = logging.getLogger(__name__)

COVER_MARKER = "couv"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

# Protection against zip bombs / absurd archives.
MAX_FILES = 3000
MAX_TOTAL_UNCOMPRESSED = 4 * 1024 ** 3  # 4 GiB

EXIF_IFD = 0x8769
EXIF_DATETIME_ORIGINAL = 0x9003
EXIF_DATETIME_DIGITIZED = 0x9004
EXIF_DATETIME = 0x0132  # in the main IFD


class ImportArchiveError(Exception):
    """The archive as a whole cannot be imported."""


@dataclass
class ChantierResult:
    folder: str
    status: str  # "created" | "skipped" | "error"
    chantier: Chantier | None = None
    pictures: int = 0
    date: datetime.date | None = None
    messages: list = field(default_factory=list)


def _natural_key(text):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


def _is_ignored(path):
    parts = path.split("/")
    return any(p.startswith(".") or p == "__MACOSX" for p in parts)


def read_exif_date(data):
    """Return the capture date of an image from its EXIF data, or None."""
    try:
        with Image.open(BytesIO(data)) as img:
            exif = img.getexif()
            candidates = []
            try:
                sub = exif.get_ifd(EXIF_IFD)
                candidates += [sub.get(EXIF_DATETIME_ORIGINAL), sub.get(EXIF_DATETIME_DIGITIZED)]
            except Exception:  # malformed sub-IFD
                pass
            candidates.append(exif.get(EXIF_DATETIME))
    except (UnidentifiedImageError, OSError, ValueError):
        return None

    for raw in candidates:
        if not raw:
            continue
        if isinstance(raw, bytes):
            raw = raw.decode("ascii", "ignore")
        try:
            return datetime.datetime.strptime(str(raw).strip()[:19], "%Y:%m:%d %H:%M:%S").date()
        except ValueError:
            continue
    return None


def group_archive(zf):
    """Map folder path -> sorted list of ZipInfo for the pictures it directly holds."""
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > MAX_FILES:
        raise ImportArchiveError(f"Archive trop volumineuse : {len(infos)} fichiers (maximum {MAX_FILES}).")
    if sum(i.file_size for i in infos) > MAX_TOTAL_UNCOMPRESSED:
        raise ImportArchiveError("Archive trop volumineuse une fois décompressée.")

    folders = {}
    for info in infos:
        path = info.filename.replace("\\", "/")
        if _is_ignored(path):
            continue
        folder, filename = posixpath.split(path)
        if not folder:  # loose files at the root belong to no chantier
            continue
        if posixpath.splitext(filename)[1].lower() not in IMAGE_EXTENSIONS:
            continue
        folders.setdefault(folder, []).append((filename, info))

    for items in folders.values():
        items.sort(key=lambda it: _natural_key(it[0]))
    return dict(sorted(folders.items(), key=lambda kv: _natural_key(kv[0])))


def _import_folder(zf, folder, items):
    name = posixpath.basename(folder)
    result = ChantierResult(folder=folder, status="error")

    if Chantier.objects.filter(name=name).exists():
        result.status = "skipped"
        result.messages.append("Un chantier portant ce nom existe déjà.")
        return result

    payloads = []  # (filename, bytes, is_cover)
    cover_seen = False
    for filename, info in items:
        stem = posixpath.splitext(filename)[0]
        is_cover = stem.lower() == COVER_MARKER and not cover_seen
        cover_seen = cover_seen or is_cover
        data = zf.read(info)
        try:
            with Image.open(BytesIO(data)) as img:
                img.verify()
        except Exception:
            result.messages.append(f"{filename} : image illisible, ignorée.")
            continue
        payloads.append((filename, data, is_cover))

    if not payloads:
        result.messages.append("Aucune image valide.")
        return result

    if not cover_seen:
        result.messages.append(f"Pas d'image « {COVER_MARKER} » : aucune couverture définie.")

    # Date: the cover's if it has one, otherwise the earliest among the pictures.
    cover_date = next((read_exif_date(d) for _, d, c in payloads if c), None)
    dates = [cover_date] if cover_date else sorted(
        d for d in (read_exif_date(data) for _, data, _ in payloads) if d
    )[:1]
    if dates:
        work_date = dates[0]
    else:
        work_date = datetime.date.today()
        result.messages.append("Aucune date dans les métadonnées : date du jour utilisée, à corriger.")

    with transaction.atomic():
        chantier = Chantier.objects.create(name=name, date_of_work=work_date)
        for filename, data, is_cover in payloads:
            # Unique per chantier: S3 storage overwrites same-named files (every folder has a "couv"),
            # and thumbnail names are derived from this one.
            unique_name = f"{chantier.pk}-{filename}"
            Picture(chantier=chantier, is_main=is_cover, picture=ContentFile(data, name=unique_name)).save()

    result.status = "created"
    result.chantier = chantier
    result.pictures = len(payloads)
    result.date = work_date
    return result


def import_archive(fileobj):
    """Import every chantier found in the zip ``fileobj``; returns a list of ChantierResult."""
    try:
        zf = zipfile.ZipFile(fileobj)
    except zipfile.BadZipFile:
        raise ImportArchiveError("Ce fichier n'est pas une archive zip valide.")

    with zf:
        folders = group_archive(zf)
        if not folders:
            raise ImportArchiveError("Aucun dossier contenant des images n'a été trouvé dans l'archive.")

        results = []
        for folder, items in folders.items():
            try:
                results.append(_import_folder(zf, folder, items))
            except Exception as exc:  # one bad folder must not abort the others
                logger.exception("Bulk import failed for folder %s", folder)
                results.append(ChantierResult(folder=folder, status="error", messages=[f"Erreur : {exc}"]))
        return results
