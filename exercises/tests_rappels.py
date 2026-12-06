from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Classe, User

from .models import RappelImage, Theme
from .rappels import rendre_rappels

# Mêmes réglages de stockage que tests.py (pas de manifeste de fichiers statiques) + dossier
# temporaire pour les images envoyées.
STORAGES_TEST = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}


class RenduRappelsTests(TestCase):
    def test_vide(self):
        self.assertEqual(rendre_rappels("   \n"), "")
        self.assertEqual(rendre_rappels(None), "")

    def test_titres_et_tableaux(self):
        html = rendre_rappels("## Titre\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
        self.assertIn("<h2>Titre</h2>", html)
        self.assertIn("<table>", html)
        self.assertIn("<td>1</td>", html)

    def test_un_cadre_par_titre(self):
        html = rendre_rappels("Intro\n\n## A\n\ntexte\n\n```python exec\nprint(1)\n```\n\n## B\n\n- x\n")
        self.assertEqual(html.count('<section class="rappels-section">'), 3)  # intro + A + B
        self.assertEqual(html.count("</section>"), 3)
        self.assertTrue(html.startswith('<section class="rappels-section"><p>Intro</p>'))
        # le bloc exécutable reste dans la section A, avant le titre B
        self.assertLess(html.index("rappel-exec"), html.index("<h2>B</h2>"))
        self.assertEqual(rendre_rappels("## Seul\n\ntexte").count("<section"), 1)

    def test_formules_protegees_du_markdown(self):
        # Les _ et \ ne doivent pas être interprétés comme du Markdown.
        html = rendre_rappels("Soit $x_1 + y_2$ puis\n\n$$\\sum_{i=1}^n i_k$$\n")
        self.assertIn("$x_1 + y_2$", html)
        self.assertIn("$$\\sum_{i=1}^n i_k$$", html)
        self.assertNotIn("<em>", html)

    def test_formule_echappee(self):
        html = rendre_rappels("$a<b$")
        self.assertIn("$a&lt;b$", html)

    def test_dollar_dans_le_code_ou_le_texte_n_est_pas_une_formule(self):
        html = rendre_rappels("Ça coûte 5$ et 6$.\n\nCode `a_1 $ b_2` ici.\n\n```python\nx = '$a_1$'\n```\n")
        self.assertIn("5$ et 6$", html)
        self.assertIn("<code>a_1 $ b_2</code>", html)
        self.assertIn("$a_1$", html)  # resté dans le bloc de code, tel quel
        self.assertNotIn("ZZRAPPEL", html)

    def test_bloc_executable(self):
        html = rendre_rappels("Avant\n\n```python exec\nfor i in range(3):\n    print('<b>', i)\n```\n\nAprès")
        self.assertIn('class="rappel-exec"', html)
        self.assertIn("print(&#x27;&lt;b&gt;&#x27;, i)", html)
        self.assertNotIn("readonly", html)  # l'étudiant peut modifier le code
        self.assertIn("rappel-exec-reset", html)
        self.assertNotIn("<p><div", html)
        self.assertNotIn("ZZRAPPEL", html)

    def test_retours_a_la_ligne_windows(self):
        # Le champ de l'admin envoie du « \r\n » : le rendu doit être identique à celui en « \n ».
        texte = "Avant\n\n```python exec\na = 3\nprint(a)\n```\n\nSoit $x_1$.\n\n- un\n- deux\n"
        self.assertEqual(rendre_rappels(texte.replace("\n", "\r\n")), rendre_rappels(texte))
        self.assertIn('class="rappel-exec"', rendre_rappels(texte.replace("\n", "\r\n")))
        self.assertIn("a = 3\nprint(a)</textarea>", rendre_rappels(texte.replace("\n", "\r\n")))

    def test_bloc_python_simple_n_est_pas_executable(self):
        html = rendre_rappels("```python\nprint(1)\n```\n")
        self.assertNotIn("rappel-exec", html)
        self.assertIn('<code class="language-python">', html)

    def test_html_dangereux_retire(self):
        html = rendre_rappels('<script>alert(1)</script><img src="x" onerror="alert(1)"><a href="javascript:alert(1)">l</a>')
        self.assertNotIn("<script", html)
        self.assertNotIn("onerror", html)
        self.assertNotIn("javascript:", html)
        self.assertNotIn("<img", html)

    def test_images(self):
        images = {"s.svg": "/media/rappels/t/s.svg"}
        html = rendre_rappels("![schéma](s.svg) ![ext](https://exemple.com/x.png) ![inc](nope.png)", images)
        self.assertIn('<img alt="schéma" src="/media/rappels/t/s.svg">', html)
        self.assertNotIn("exemple.com", html.replace("image introuvable : https://exemple.com/x.png", ""))
        self.assertIn("image introuvable : nope.png", html)
        self.assertEqual(html.count("<img"), 1)


@override_settings(STORAGES=STORAGES_TEST, PAS_A_PAS_ELEVES=False)
class VuesRappelsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.classe = Classe.objects.create(name="PCSI", slug="pcsi")
        cls.theme = Theme.objects.create(name="Boucles", slug="boucles", rappels="## Rappel\n\nUne **boucle**.")
        cls.theme.enabled_for_classes.add(cls.classe)
        cls.sans = Theme.objects.create(name="Vide", slug="vide")
        cls.sans.enabled_for_classes.add(cls.classe)
        cls.eleve = User.objects.create_user("eleve-r", "mdp-test-123", role=User.ELEVE, classe=cls.classe)
        cls.autre = User.objects.create_user(
            "eleve-r2", "mdp-test-123", role=User.ELEVE,
            classe=Classe.objects.create(name="MPSI", slug="mpsi"),
        )

    def test_ligne_dans_la_liste_seulement_si_rappels(self):
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("exercise_list", args=["boucles"]))
        self.assertContains(r, 'class="rappels-row"')
        self.assertContains(r, reverse("rappels", args=["boucles"]))
        r = self.client.get(reverse("exercise_list", args=["vide"]))
        self.assertNotContains(r, "rappels-row")

    def test_ligne_rappels_avant_la_description_des_tables_sql(self):
        Theme.objects.filter(pk=self.theme.pk).update(
            sql_setup="CREATE TABLE livres (id INTEGER PRIMARY KEY, titre TEXT);"
        )
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("exercise_list", args=["boucles"]))
        html = r.content.decode()
        self.assertIn("schema-summary", html)
        self.assertLess(html.index("rappels-row"), html.index("schema-summary"))

    def test_page(self):
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertContains(r, "<strong>boucle</strong>")
        self.assertNotContains(r, "codemirror")  # ni code exécutable ni bloc coloré : rien à charger

    def test_page_avec_code_executable_charge_l_editeur(self):
        Theme.objects.filter(pk=self.theme.pk).update(rappels="```python exec\nprint(1)\n```")
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertContains(r, "codemirror")
        self.assertContains(r, "js/rappels.js")
        self.assertNotContains(r, "rappels-coloration.js")  # pas de bloc non exécutable à colorer

    def test_page_avec_bloc_sql_charge_la_coloration_seule(self):
        Theme.objects.filter(pk=self.theme.pk).update(rappels="```sql\nSELECT titre FROM livres;\n```")
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertContains(r, 'class="language-sql"')
        self.assertContains(r, "mode/sql/sql.min.js")
        self.assertContains(r, "rappels-coloration.js")
        self.assertNotContains(r, "js/rappels.js")  # ni éditeur ni moteur Python

    def test_page_avec_bloc_python_simple_charge_la_coloration(self):
        Theme.objects.filter(pk=self.theme.pk).update(rappels="```python\nx = 1\n```")
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertContains(r, "rappels-coloration.js")
        self.assertNotContains(r, "js/rappels.js")

    def test_sans_rappels_redirige_vers_les_exercices(self):
        self.client.force_login(self.eleve)
        r = self.client.get(reverse("rappels", args=["vide"]))
        self.assertRedirects(r, reverse("exercise_list", args=["vide"]), fetch_redirect_response=False)

    def test_visibilite_du_theme(self):
        self.client.force_login(self.autre)
        r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertRedirects(r, reverse("theme_list"), fetch_redirect_response=False)

    def test_anonyme_redirige_vers_la_connexion(self):
        r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login/", r["Location"])

    def test_image_du_theme_dans_la_page(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp, self.settings(MEDIA_ROOT=tmp):
            RappelImage.objects.create(
                theme=self.theme,
                fichier=SimpleUploadedFile("schema.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
            )
            Theme.objects.filter(pk=self.theme.pk).update(rappels="![un schéma](schema.svg)")
            self.client.force_login(self.eleve)
            r = self.client.get(reverse("rappels", args=["boucles"]))
        self.assertContains(r, 'src="/media/rappels/boucles/schema')
        self.assertContains(r, 'alt="un schéma"')
