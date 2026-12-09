"""Une carte est reconnue par son identifiant (guid) au partage, à la récupération et à l'import :
plusieurs copies d'une même carte (ex. un .apkg échangé entre élèves) n'en font qu'une pour un
troisième élève, qui ne peut jamais en avoir deux dans sa révision."""
import os
import tempfile

import genanki
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from .apkg_import import importer_apkg
from .models import Card, Deck, Note
from .tests_rangement import AJAX, CONFIG, eleve, prof

GUID = "guid-commun-1"


def copie(auteur, deck, question="Q", guid=GUID, partagee=True):
    note = Note.objects.create(
        deck=deck, question=question, reponse="R", cree_par=auteur, guid=guid, partagee_avec_classe=partagee)
    Card.objects.create(note=note, etudiant=auteur, deck=deck)
    return note


def paquet_de(user, nom, slug):
    return Deck.objects.create(nom=nom, slug=slug, cree_par=user, matiere="anglais")


def apkg(guid=GUID, question="Q"):
    modele = genanki.Model(
        1968100422, "Basique", fields=[{"name": "Front"}, {"name": "Back"}],
        templates=[{"name": "Carte 1", "qfmt": "{{Front}}", "afmt": "{{Back}}"}])
    paquet = genanki.Deck(2059400110, "Anglais")
    paquet.add_note(genanki.Note(model=modele, fields=[question, "R"], guid=guid))
    with tempfile.TemporaryDirectory() as dossier:
        chemin = os.path.join(dossier, "t.apkg")
        genanki.Package(paquet).write_to_file(chemin)
        return SimpleUploadedFile("t.apkg", open(chemin, "rb").read())


@override_settings(**CONFIG)
class PartageParGuidTests(TestCase):
    def setUp(self):
        self.philomene, self.antoine, self.zoe = eleve("philo-g"), eleve("antoine-g"), eleve("zoe-g")
        # Philomène d'abord (note la plus ancienne), puis Antoine : même guid, deux notes.
        self.n_philo = copie(self.philomene, paquet_de(self.philomene, "Presse", "presse-p"), "quotidien")
        self.n_antoine = copie(self.antoine, paquet_de(self.antoine, "Presse", "presse-a"), "quotidien")
        self.client.force_login(self.zoe)

    def _notes_vues(self):
        page = self.client.get(reverse("anki_review:partage_etudiants"))
        self.assertEqual(page.status_code, 200)
        return [(g["cree_par"], i["note"], i["statut"]) for g in page.context["groupes_partages"] for i in g["notes"]]

    def test_un_troisieme_eleve_ne_voit_que_la_version_la_plus_ancienne(self):
        vues = self._notes_vues()
        self.assertEqual(len(vues), 1)
        self.assertEqual((vues[0][0], vues[0][1]), (self.philomene, self.n_philo))

    def test_si_la_plus_ancienne_n_est_plus_partagee_l_autre_apparait(self):
        Note.objects.filter(pk=self.n_philo.pk).update(partagee_avec_classe=False)
        vues = self._notes_vues()
        self.assertEqual([(v[0], v[1]) for v in vues], [(self.antoine, self.n_antoine)])

    def test_carte_deja_possedee_sous_un_autre_note_du_meme_guid(self):
        # Zoé a déjà la version d'Antoine : celle de Philomène (affichée) est « déjà là ».
        Card.objects.create(note=self.n_antoine, etudiant=self.zoe, deck=paquet_de(self.zoe, "P", "p-z"))
        vues = self._notes_vues()
        self.assertEqual([(v[1], v[2]) for v in vues], [(self.n_philo, "deja")])

    def test_ajouter_ne_cree_pas_une_seconde_carte_du_meme_guid(self):
        self.client.post(reverse("anki_review:ajouter_carte_partagee", args=[self.n_philo.id]), **AJAX)
        self.assertEqual(Card.objects.filter(etudiant=self.zoe).count(), 1)
        reponse = self.client.post(reverse("anki_review:ajouter_carte_partagee", args=[self.n_antoine.id]), **AJAX)
        self.assertEqual(reponse.json(), {"cree": False})
        self.assertEqual(Card.objects.filter(etudiant=self.zoe).count(), 1)

    def test_tout_ajouter_saute_les_cartes_de_meme_guid_deja_presentes(self):
        self.client.post(reverse("anki_review:ajouter_carte_partagee", args=[self.n_philo.id]), **AJAX)
        copie(self.antoine, self.n_antoine.deck, "autre carte", guid="guid-2")
        reponse = self.client.post(
            reverse("anki_review:ajouter_paquet_partage", args=[self.n_antoine.deck_id, self.antoine.id]), **AJAX)
        self.assertEqual(reponse.json()["nouvelles"], 1)
        self.assertEqual(Card.objects.filter(etudiant=self.zoe).count(), 2)

    def test_chacun_garde_et_modifie_sa_carte(self):
        Note.objects.filter(pk=self.n_philo.pk).update(question="corrigée")
        self.n_antoine.refresh_from_db()
        self.assertEqual(self.n_antoine.question, "quotidien")


@override_settings(**CONFIG)
class ImportParGuidTests(TestCase):
    def setUp(self):
        self.p, self.a = eleve("philo-i"), eleve("antoine-i")
        self.n_p = copie(self.p, paquet_de(self.p, "Presse", "presse-ip"), "quotidien")
        self.n_a = copie(self.a, paquet_de(self.a, "Presse", "presse-ia"), "quotidien")
        self.zoe = eleve("zoe-i")

    def test_import_se_rattache_a_la_version_la_plus_ancienne(self):
        resume = importer_apkg(apkg(), self.zoe)
        self.assertEqual(resume["notes_recuperees"], 1)
        self.assertEqual(Card.objects.get(etudiant=self.zoe).note, self.n_p)

    def test_reimport_ne_cree_pas_de_seconde_carte_meme_si_on_a_l_autre_version(self):
        Card.objects.create(note=self.n_a, etudiant=self.zoe, deck=paquet_de(self.zoe, "P", "p-zi"))
        resume = importer_apkg(apkg(), self.zoe)
        self.assertEqual((resume["notes_recuperees"], resume["notes_deja_a_soi"]), (0, 1))
        self.assertEqual(Card.objects.filter(etudiant=self.zoe).count(), 1)

    def test_le_professeur_passe_avant_les_eleves(self):
        enseignant = prof("prof-guid")
        n_prof = copie(enseignant, paquet_de(enseignant, "Officiel", "officiel"), "quotidien")
        importer_apkg(apkg(), self.zoe)
        self.assertEqual(Card.objects.get(etudiant=self.zoe).note, n_prof)

    def test_carte_privee_de_l_original_donne_toujours_une_copie(self):
        Note.objects.filter(pk__in=[self.n_p.pk, self.n_a.pk]).update(partagee_avec_classe=False)
        resume = importer_apkg(apkg(), self.zoe)
        self.assertEqual((resume["notes_creees"], resume["notes_recuperees"]), (1, 0))


@override_settings(**CONFIG)
class PartageRangeParMatiereTests(TestCase):
    """Dans « Partagé par la classe », les paquets des autres élèves sont rangés par matière,
    puis partie, puis paquet — comme « Mes paquets »."""

    def test_les_paquets_partages_sont_ranges_par_matiere_et_partie(self):
        ami, zoe = eleve("ami-m"), eleve("zoe-m")
        anglais = Deck.objects.create(nom="Vocabulaire", slug="vocab-m", cree_par=ami, matiere="anglais")
        elec = Deck.objects.create(
            nom="C1 - Bases", slug="c1-m", cree_par=ami, matiere="physique", partie="Électricité")
        libre = Deck.objects.create(nom="Divers", slug="divers-m", cree_par=ami)
        copie(ami, anglais, "mot", guid="g-m-1")
        copie(ami, elec, "loi d'Ohm", guid="g-m-2")
        copie(ami, libre, "autre", guid="g-m-3")

        self.client.force_login(zoe)
        page = self.client.get(reverse("anki_review:partage_etudiants"))
        self.assertEqual(page.status_code, 200)
        matieres = {m["valeur"]: m for m in page.context["matieres_partagees"]}
        self.assertEqual(set(matieres), {"anglais", "physique", "sans-matiere"})
        self.assertEqual([p["nom"] for p in matieres["physique"]["parties"]], ["Électricité"])
        self.assertEqual(matieres["physique"]["parties"][0]["paquets"][0]["deck"], elec)
        self.assertEqual(matieres["anglais"]["paquets"][0]["deck"], anglais)
        self.assertContains(page, "Électricité")
        self.assertContains(page, "C1 - Bases")

    def test_etat_de_recuperation_par_paquet_partie_et_matiere(self):
        ami, zoe = eleve("ami-e"), eleve("zoe-e")
        c1 = Deck.objects.create(nom="C1", slug="c1-e", cree_par=ami, matiere="physique", partie="Électricité")
        c2 = Deck.objects.create(nom="C2", slug="c2-e", cree_par=ami, matiere="physique", partie="Ondes")
        n1 = copie(ami, c1, "Ohm", guid="g-e-1")
        copie(ami, c1, "Nœuds", guid="g-e-2")
        copie(ami, c2, "Onde", guid="g-e-3")
        # Zoé a déjà une des deux cartes d'Électricité, rien en Ondes.
        Card.objects.create(note=n1, etudiant=zoe, deck=Deck.objects.create(nom="Mien", slug="mien-e", cree_par=zoe))

        self.client.force_login(zoe)
        page = self.client.get(reverse("anki_review:partage_etudiants"))
        physique = page.context["matieres_partagees"][0]
        parties = {p["nom"]: p for p in physique["parties"]}
        self.assertEqual(parties["Électricité"]["etat"], "differente")
        self.assertEqual(parties["Ondes"]["etat"], "absente")
        self.assertEqual(physique["etat"], "differente")
        self.assertContains(page, 'class="ie-btn-action js-ajout-partie"')

        # Tout récupéré : la matière et les parties passent au vert, plus de bouton « Tout ajouter ».
        for paquet in (c1, c2):
            self.client.post(reverse("anki_review:ajouter_paquet_partage", args=[paquet.id, ami.id]), **AJAX)
        page = self.client.get(reverse("anki_review:partage_etudiants"))
        physique = page.context["matieres_partagees"][0]
        self.assertEqual(physique["etat"], "identique")
        self.assertEqual({p["etat"] for p in physique["parties"]}, {"identique"})
        self.assertNotContains(page, 'class="ie-btn-action js-ajout-partie"')


@override_settings(**CONFIG)
class RetirerCartesPartageesTests(TestCase):
    def setUp(self):
        self.ami, self.zoe = eleve("ami-r"), eleve("zoe-r")
        self.paquet = Deck.objects.create(nom="C1", slug="c1-r", cree_par=self.ami, matiere="physique", partie="Électricité")
        self.n1 = copie(self.ami, self.paquet, "Ohm", guid="g-r-1")
        self.n2 = copie(self.ami, self.paquet, "Nœuds", guid="g-r-2")
        self.mien = Deck.objects.create(nom="Mien", slug="mien-r", cree_par=self.zoe)
        for note in (self.n1, self.n2):
            Card.objects.create(note=note, etudiant=self.zoe, deck=self.mien)
        self.client.force_login(self.zoe)

    def test_retirer_une_carte_ne_touche_que_ma_carte(self):
        reponse = self.client.post(reverse("anki_review:retirer_carte_partagee", args=[self.n1.id]), **AJAX)
        self.assertEqual(reponse.json(), {"retirees": 1})
        self.assertFalse(Card.objects.filter(etudiant=self.zoe, note=self.n1).exists())
        self.assertTrue(Card.objects.filter(etudiant=self.zoe, note=self.n2).exists())
        self.assertTrue(Note.objects.filter(pk=self.n1.pk, cree_par=self.ami).exists())
        self.assertTrue(Card.objects.filter(etudiant=self.ami, note=self.n1).exists())

    def test_tout_retirer_un_paquet(self):
        reponse = self.client.post(
            reverse("anki_review:retirer_paquet_partage", args=[self.paquet.id, self.ami.id]), **AJAX)
        self.assertEqual(reponse.json(), {"retirees": 2})
        self.assertFalse(Card.objects.filter(etudiant=self.zoe).exists())
        self.assertEqual(Card.objects.filter(etudiant=self.ami).count(), 2)

    def test_on_ne_retire_jamais_une_carte_qu_on_a_ecrite(self):
        # Zoé a sa propre copie (même identifiant) d'une carte que son ami partage aussi.
        sienne = copie(self.zoe, self.mien, "Ma version", guid="g-r-3", partagee=False)
        copie(self.ami, self.paquet, "Version de l'ami", guid="g-r-3")
        reponse = self.client.post(reverse("anki_review:retirer_paquet_partage", args=[self.paquet.id, self.ami.id]), **AJAX)
        self.assertEqual(reponse.json(), {"retirees": 2})  # n1 et n2, pas la carte de Zoé
        self.assertTrue(Card.objects.filter(etudiant=self.zoe, note=sienne).exists())

    def test_boutons_retirer_selon_les_cartes_recuperees(self):
        bouton = 'js-retrait-partie"\n                          style="display:{}'
        page = self.client.get(reverse("anki_review:partage_etudiants"))
        self.assertContains(page, bouton.format("inline-block"))  # partie entièrement ajoutée
        # Une carte de plus, pas encore ajoutée : « Tout retirer » disparaît (partie incomplète).
        copie(self.ami, self.paquet, "Puissance", guid="g-r-9")
        page = self.client.get(reverse("anki_review:partage_etudiants"))
        self.assertContains(page, bouton.format("none"))
        self.assertNotContains(page, bouton.format("inline-block"))

    def test_le_professeur_ne_peut_pas_retirer_ici(self):
        self.client.force_login(prof("prof-ret"))
        reponse = self.client.post(reverse("anki_review:retirer_carte_partagee", args=[self.n1.id]), **AJAX)
        self.assertEqual(reponse.status_code, 403)
