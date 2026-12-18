"""Ordre des parties (sous-matières) réglé par les professeurs, commun à tous."""
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Deck, OrdrePartie
from .tests_parties import paquet
from .tests_rangement import CONFIG, eleve, prof
from .views import _grouper_matieres


def noms_parties(matieres, matiere="physique"):
    m = next(m for m in matieres if m["valeur"] == matiere)
    return [p["nom"] for p in m["parties"]]


def items(*decks):
    return [{"deck": d} for d in decks]


@override_settings(**CONFIG)
class OrdrePartiesTests(TestCase):
    def setUp(self):
        self.prof = prof()
        self.decks = [paquet(self.prof, f"C-{p}", partie=p) for p in ("Optique", "Électricité", "Mécanique")]

    def test_alphabetique_par_defaut(self):
        self.assertEqual(noms_parties(_grouper_matieres(items(*self.decks))),
                         ["Électricité", "Mécanique", "Optique"])

    def test_rang_prioritaire_puis_alphabetique_pour_le_reste(self):
        OrdrePartie.objects.create(matiere="physique", partie="Optique", rang=0)
        self.assertEqual(noms_parties(_grouper_matieres(items(*self.decks))),
                         ["Optique", "Électricité", "Mécanique"])

    def test_deplacer_cree_les_rangs_et_echange(self):
        self.client.force_login(self.prof)
        r = self.client.post(reverse("anki_review:deplacer_partie", args=["physique"]),
                             {"partie": "Optique", "voisine": "Mécanique"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(noms_parties(_grouper_matieres(items(*self.decks))),
                         ["Électricité", "Optique", "Mécanique"])

    def test_ordre_vu_par_un_eleve_avec_ses_propres_parties(self):
        e = eleve("alice")
        d1, d2 = paquet(e, "A1", partie="Optique", slug="a1"), paquet(e, "A2", partie="Électricité", slug="a2")
        OrdrePartie.objects.create(matiere="physique", partie="Optique", rang=0)
        self.assertEqual(noms_parties(_grouper_matieres(items(d1, d2))), ["Optique", "Électricité"])

    def test_eleve_ne_peut_pas_deplacer(self):
        self.client.force_login(eleve("bob"))
        r = self.client.post(reverse("anki_review:deplacer_partie", args=["physique"]),
                             {"partie": "Optique", "voisine": "Mécanique"})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(OrdrePartie.objects.exists())

    def test_get_refuse_et_partie_inconnue_sans_effet(self):
        self.client.force_login(self.prof)
        url = reverse("anki_review:deplacer_partie", args=["physique"])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.post(url, {"partie": "Optique", "voisine": "Inconnue"})
        self.assertFalse(OrdrePartie.objects.exists())

    def test_fleches_visibles_pour_le_prof_seulement(self):
        self.client.force_login(self.prof)
        html = self.client.get(reverse("anki_review:edition")).content.decode()
        self.assertIn("Monter la partie", html)
        self.client.force_login(eleve("carl"))
        html = self.client.get(reverse("anki_review:edition")).content.decode()
        self.assertNotIn("Monter la partie", html)


@override_settings(**CONFIG)
class OrdreCartesPartageTests(TestCase):
    def test_cartes_du_partage_dans_l_ordre_de_creation(self):
        from .tests_rangement import carte_de
        auteur, lecteur = prof("auteur-p"), eleve("lecteur")
        deck = paquet(auteur, "Optique", partie="")
        for texte in ("première", "deuxième", "troisième"):
            carte_de(auteur, deck, texte)
        self.client.force_login(lecteur)
        html = self.client.get(reverse("anki_review:partage_etudiants")).content.decode()
        self.assertLess(html.index("première"), html.index("deuxième"))
        self.assertLess(html.index("deuxième"), html.index("troisième"))
