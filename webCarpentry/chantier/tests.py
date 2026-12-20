import datetime
import shutil
import tempfile
import zipfile
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .importer import ImportArchiveError, import_archive
from .models import Chantier

MEDIA = tempfile.mkdtemp()


def jpeg(date=None, color="red"):
    img = Image.new("RGB", (40, 30), color)
    exif = Image.Exif()
    if date:
        exif.get_ifd(0x8769)[0x9003] = date.strftime("%Y:%m:%d %H:%M:%S")
    buf = BytesIO()
    img.save(buf, "JPEG", exif=exif)
    return buf.getvalue()


def make_zip(files):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    buf.seek(0)
    return buf


@override_settings(MEDIA_ROOT=MEDIA)
class BulkImportTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def test_each_folder_becomes_a_chantier(self):
        archive = make_zip({
            "Maison Dupont/couv.jpg": jpeg(datetime.datetime(2024, 5, 17, 10, 0)),
            "Maison Dupont/2.jpg": jpeg(datetime.datetime(2024, 5, 10, 9, 0)),
            "Maison Dupont/10.jpg": jpeg(),
            "Terrasse/photo.jpg": jpeg(datetime.datetime(2023, 8, 2, 8, 0)),
            "Terrasse/Couv.JPG": jpeg(),
            "__MACOSX/Terrasse/._photo.jpg": b"junk",
            "Maison Dupont/.DS_Store": b"junk",
            "Maison Dupont/notes.txt": b"hello",
            "loose.jpg": jpeg(),
        })
        results = import_archive(archive)

        self.assertEqual([r.status for r in results], ["created", "created"])
        dupont = Chantier.objects.get(name="Maison Dupont")
        self.assertEqual(dupont.pictures_count, 3)
        self.assertEqual(dupont.date_of_work, datetime.date(2024, 5, 17))  # cover's date wins
        self.assertTrue(dupont.pictures.get(is_main=True).picture.name.split("/")[-1].split("-", 1)[1].startswith("couv"))
        self.assertEqual(dupont.thumbnail.pk, dupont.pictures.get(is_main=True).pk)

        terrasse = Chantier.objects.get(name="Terrasse")
        self.assertEqual(terrasse.pictures_count, 2)
        # cover has no EXIF -> earliest of the others
        self.assertEqual(terrasse.date_of_work, datetime.date(2023, 8, 2))
        self.assertTrue(terrasse.pictures.get(is_main=True))

    def test_same_filenames_in_different_folders_do_not_collide(self):
        a, b = import_archive(make_zip({"A/couv.jpg": jpeg(color="red"), "B/couv.jpg": jpeg(color="blue")}))
        pa, pb = a.chantier.thumbnail, b.chantier.thumbnail
        self.assertNotEqual(pa.picture.name, pb.picture.name)
        self.assertNotEqual(pa.thumbnail.name, pb.thumbnail.name)

    def test_wrapper_folder_is_transparent(self):
        results = import_archive(make_zip({"export/A/couv.jpg": jpeg(), "export/B/x.jpg": jpeg()}))
        self.assertEqual(sorted(r.chantier.name for r in results), ["A", "B"])

    def test_missing_date_and_cover_are_reported(self):
        (r,) = import_archive(make_zip({"A/x.jpg": jpeg()}))
        self.assertEqual(r.date, datetime.date.today())
        self.assertEqual(len(r.messages), 2)
        self.assertFalse(r.chantier.pictures.filter(is_main=True).exists())

    def test_existing_name_is_skipped_and_reimport_is_idempotent(self):
        archive = {"A/couv.jpg": jpeg()}
        import_archive(make_zip(archive))
        (r,) = import_archive(make_zip(archive))
        self.assertEqual(r.status, "skipped")
        self.assertEqual(Chantier.objects.filter(name="A").count(), 1)

    def test_corrupt_image_is_ignored(self):
        (r,) = import_archive(make_zip({"A/couv.jpg": jpeg(), "A/bad.jpg": b"not an image"}))
        self.assertEqual(r.pictures, 1)

    def test_invalid_archives(self):
        with self.assertRaises(ImportArchiveError):
            import_archive(BytesIO(b"not a zip"))
        with self.assertRaises(ImportArchiveError):
            import_archive(make_zip({"readme.txt": b"x"}))

    def test_admin_view(self):
        user = get_user_model().objects.create_superuser("admin", "a@b.c", "pw")
        self.client.force_login(user)
        self.assertContains(self.client.get(reverse("admin:chantier_chantier_changelist")), "Import en masse")
        self.assertEqual(self.client.get(reverse("admin:chantier_chantier_bulk_import")).status_code, 200)

        upload = SimpleUploadedFile("a.zip", make_zip({"Chantier X/couv.jpg": jpeg()}).read())
        resp = self.client.post(reverse("admin:chantier_chantier_bulk_import"), {"archive": upload})
        self.assertContains(resp, "Chantier X")
        self.assertTrue(Chantier.objects.filter(name="Chantier X").exists())

        bad = SimpleUploadedFile("a.zip", b"nope")
        resp = self.client.post(reverse("admin:chantier_chantier_bulk_import"), {"archive": bad})
        self.assertContains(resp, "pas une archive zip valide")

    def test_admin_view_open_to_any_staff_but_not_anonymous(self):
        url = reverse("admin:chantier_chantier_bulk_import")
        self.assertEqual(self.client.get(url).status_code, 302)  # redirected to login
        self.client.force_login(get_user_model().objects.create_user("u", is_staff=True, password="pw"))
        self.assertEqual(self.client.get(url).status_code, 200)


class ContactDisabledTests(TestCase):
    def test_contact_page_and_mail_endpoint_are_404_and_nav_link_hidden(self):
        self.assertEqual(self.client.get(reverse("contact")).status_code, 404)
        self.assertEqual(self.client.post(reverse("mail"), {"email": "a@b.c"}).status_code, 404)
        self.assertNotContains(self.client.get(reverse("home")), "Contact</a>")

    @override_settings(CONTACT_ENABLED=True)
    def test_can_be_reenabled(self):
        self.assertEqual(self.client.get(reverse("contact")).status_code, 200)
        self.assertContains(self.client.get(reverse("home")), "Contact</a>")
