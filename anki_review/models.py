"""
Schéma inspiré du format natif d'Anki (.anki2), adapté à Django/SQLite.

Séparation volontaire :
- Deck  : regroupement de notes (ex. "Optique")
- Note  : contenu (question/réponse), UNE SEULE fois en base même quand
          plusieurs étudiants la révisent — pas de copie par étudiant.
          Le propriétaire (cree_par) est seul à pouvoir la modifier
          directement ; une modification par quelqu'un d'autre passe par
          une PropositionModification, à valider par le propriétaire.
- Card  : progression SM-2 d'UN étudiant sur UNE note. Une note a autant de
          Card que d'étudiants qui l'ont ajoutée à leur révision, toutes
          rattachées à la MÊME Note.
- PropositionModification : correction en attente de validation par le
          propriétaire d'une note (cf. Note ci-dessus).

Les images référencées dans question/reponse sont stockées comme fichiers
(MEDIA_ROOT), pas en base64 inline — cf. balises <img src="..."> classiques,
pour rester compatible avec l'export .apkg (dossier media/ du zip).
"""
import html
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.html import strip_tags

from .html_propre import nettoyer_html


class Deck(models.Model):
    class Matiere(models.TextChoices):
        PHYSIQUE = "physique", "Physique"
        MATHEMATIQUES = "mathematiques", "Mathématiques"
        CHIMIE = "chimie", "Chimie"
        INFORMATIQUE = "informatique", "Informatique"
        SII = "sii", "SII"
        ANGLAIS = "anglais", "Anglais"
        LETTRES_PHILOSOPHIE = "lettres-philosophie", "Lettres-Philosophie"
        ALLEMAND = "allemand", "Allemand"
        ESPAGNOL = "espagnol", "Espagnol"

    nom = models.CharField(max_length=200)
    slug = models.SlugField(unique=True)
    description = models.TextField(blank=True)
    matiere = models.CharField(max_length=30, choices=Matiere.choices, blank=True, default="")
    # Sous-matière (« partie » du cours, ex. Électricité) : niveau facultatif entre la matière et
    # le paquet, qui est alors un chapitre. Texte libre (on peut en créer), sans « / » ni « :: »
    # (voir DeckForm) car il sert d'adresse (révision d'une partie) et de segment de nom Anki.
    partie = models.CharField(max_length=100, blank=True, default="")
    cree_le = models.DateTimeField(auto_now_add=True)
    cree_par = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="decks_crees",
        help_text="Propriétaire du paquet (prof ou étudiant) — seul lui (ou un prof) peut le modifier/supprimer",
    )

    class Meta:
        ordering = ["nom"]

    def __str__(self):
        return self.nom


class OrdrePartie(models.Model):
    """Rang d'une partie (sous-matière) dans sa matière, réglé par les professeurs depuis la page
    d'édition. Commun à tous les utilisateurs et identifié par le NOM de la partie (la partie
    n'est que du texte sur les paquets). Une partie sans rang passe après les autres, par ordre
    alphabétique."""
    matiere = models.CharField(max_length=30)
    partie = models.CharField(max_length=100)
    rang = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["matiere", "partie"], name="ordre_partie_unique")]
        ordering = ["matiere", "rang"]

    def __str__(self):
        return f"{self.matiere} › {self.partie} ({self.rang})"


class Note(models.Model):
    """
    Contenu d'une carte, indépendant de l'étudiant qui la révise.

    Le GUID est LA clé de compatibilité avec Anki : à l'import d'un .apkg,
    on réutilise le GUID déjà présent dans le fichier plutôt que d'en générer
    un nouveau, pour pouvoir détecter les notes déjà connues lors d'un futur
    import/partage entre étudiants (cf. logique de diff GUID évoquée en chat).
    """
    guid = models.CharField(max_length=64, default=uuid.uuid4)
    # Paquet de l'AUTEUR (le propriétaire de la note) : c'est là que celui-ci range sa carte, et
    # la provenance qui sert aux autres à ranger la leur (voir RegleRangement). Chacun range les
    # cartes qu'il a dans SES paquets, via Card.deck : ce champ ne dit rien du rangement des autres.
    deck = models.ForeignKey(
        Deck, on_delete=models.SET_NULL, null=True, blank=True, related_name="notes",
    )

    question = models.TextField(help_text="HTML autorisé, y compris <img src=\"...\">")
    reponse = models.TextField(help_text="HTML autorisé, y compris <img src=\"...\">")
    tags = models.CharField(max_length=300, blank=True, help_text="Séparés par des espaces, comme Anki")

    # Équivalent du champ `mod` d'Anki : sert à la résolution de conflit
    # lors d'un partage/fusion entre étudiants (la version la plus récente
    # l'emporte sur le contenu, jamais de fusion champ par champ).
    modifie_le = models.DateTimeField(auto_now=True)
    cree_par = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="notes_creees",
        help_text="Propriétaire de cette copie de la note (prof ou étudiant)",
    )

    # Une note personnelle d'un étudiant n'est visible que par lui tant que
    # ce champ est False. Contrairement à avant, "ajouter" une note
    # partagée ne la duplique plus — l'étudiant reçoit juste sa propre Card
    # (progression) sur CETTE MÊME Note, cf. anki_review.views.ajouter_carte_partagee.
    partagee_avec_classe = models.BooleanField(default=False)
    # Date à laquelle la note a été partagée (None si privée, ou partagée avant l'ajout de
    # ce champ). Sert aux notifications hebdomadaires « nouvelles cartes » : posée par les
    # vues qui (dé)partagent une note, PAS par save() — sinon chaque modification d'une
    # vieille note partagée la ferait passer pour une nouveauté.
    partagee_le = models.DateTimeField(null=True, blank=True)

    # Carte réversible (cf. NoteForm.CHOIX_TYPE_CARTE) : lien vers l'autre
    # moitié de la paire, comme Anki où une note "Basic (and reversed
    # card)" génère 2 cartes à partir des MÊMES champs — sauf que chez nous
    # ce sont 2 lignes Note distinctes (pas de notion de "modèle de carte"
    # dans notre schéma), synchronisées via save() ci-dessous plutôt que
    # partageant littéralement les mêmes champs. SET_NULL plutôt que CASCADE
    # : supprimer une moitié rend l'autre indépendante plutôt que de la
    # supprimer aussi en cascade (un choix délibéré, pas un oubli).
    note_miroir = models.OneToOneField(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="Autre moitié d'une paire recto-verso/verso-recto — modifier l'une met à jour l'autre (inversée).",
    )

    class Meta:
        ordering = ["id"]

    def __str__(self):
        return f"{self.deck.nom if self.deck_id else '—'} — {self.question[:40]}"

    def titre_affichage(self):
        """Ce qu'il faut montrer dans une liste (Édition, Import/Export) :
        la question, nettoyée de son HTML ET de ses codes d'entité comme
        &nbsp; (strip_tags seul ne décode pas ces codes, laissant "&nbsp;"
        affiché tel quel) — jamais utilisé pour l'écran de révision
        lui-même, qui montre toujours la vraie Question."""
        return html.unescape(strip_tags(self.question))

    def sens_affichage(self):
        """Pour une carte réversible (note_miroir renseigné) : "(recto →
        verso)" pour celle créée en premier, "(verso → recto)" pour son
        miroir — déduit de l'ordre de création (id le plus petit = sens
        original saisi), il n'y a pas de champ dédié pour ça. Chaîne vide
        pour une carte normale."""
        if not self.note_miroir_id:
            return ""
        return "(recto → verso)" if self.id < self.note_miroir_id else "(verso → recto)"

    def bandes_apercu(self):
        """("R", "V") normalement — le champ question porte le recto, la
        réponse le verso. Pour la moitié "verso -> recto" d'une carte
        réversible (cf. sens_affichage), c'est l'inverse : le champ
        question contient en fait le contenu d'origine du VERSO, d'où
        ("V", "R") pour ne pas afficher une lettre trompeuse dans l'aperçu."""
        if self.note_miroir_id and self.id > self.note_miroir_id:
            return "V", "R"
        return "R", "V"

    def save(self, *args, **kwargs):
        # HTML nettoyé à CHAQUE enregistrement, quelle que soit l'origine (éditeur, import
        # .apkg, proposition acceptée, admin) : voir html_propre.py.
        self.question = nettoyer_html(self.question)
        self.reponse = nettoyer_html(self.reponse)
        super().save(*args, **kwargs)
        # Carte réversible : répercute automatiquement sur l'autre moitié
        # (question/réponse inversées, le reste identique) — via un simple
        # UPDATE en base, jamais un second .save(), pour éviter tout risque
        # de boucle infinie entre les deux notes liées.
        if self.note_miroir_id:
            Note.objects.filter(pk=self.note_miroir_id).update(
                deck=self.deck_id, tags=self.tags,
                question=self.reponse, reponse=self.question,
            )


class Card(models.Model):
    """
    Progression SM-2 d'un étudiant sur une note donnée.

    Une carte importée par un nouvel étudiant démarre TOUJOURS à l'état
    neuf (repetitions=0, ease_factor par défaut), même si la note existait
    déjà ailleurs avec un historique — comportement identique à l'import
    Anki natif.
    """

    class File(models.TextChoices):
        NOUVELLE = "new", "Nouvelle"
        APPRENTISSAGE = "learning", "En apprentissage"
        REVISION = "review", "En révision"

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="cards")
    etudiant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cartes_anki"
    )
    # Le paquet, À MOI, dans lequel cette carte est rangée : chacun range les cartes qu'il a dans
    # ses propres paquets, que personne d'autre ne voit. Une carte posée sans paquet est rangée
    # automatiquement (règle de rangement, sinon paquet de même nom que l'original) : voir
    # decks.paquet_par_defaut.
    deck = models.ForeignKey(Deck, on_delete=models.CASCADE, related_name="cartes")
    # Sert à déterminer qui, parmi plusieurs détenteurs d'une même note,
    # l'a récupérée en premier — utilisé pour le transfert de propriété
    # quand le propriétaire d'origine supprime sa carte (cf.
    # anki_review.views.supprimer_note).
    cree_le = models.DateTimeField(auto_now_add=True)

    file = models.CharField(max_length=10, choices=File.choices, default=File.NOUVELLE)
    intervalle_jours = models.FloatField(default=0)
    facteur_facilite = models.FloatField(default=2.5)  # ease factor, valeur SM-2 standard
    repetitions = models.PositiveIntegerField(default=0)
    echecs = models.PositiveIntegerField(default=0, help_text="Nombre de fois répondu 'Again'")

    prochaine_revision = models.DateTimeField(default=timezone.now)
    derniere_revision = models.DateTimeField(null=True, blank=True)
    suspendue = models.BooleanField(default=False)

    class Meta:
        unique_together = [("note", "etudiant")]
        indexes = [
            models.Index(fields=["etudiant", "prochaine_revision"]),
        ]

    def __str__(self):
        return f"{self.etudiant} — {self.note_id} (échéance {self.prochaine_revision:%d/%m})"

    def save(self, *args, **kwargs):
        if self.deck_id is None:
            from . import decks
            self.deck = decks.paquet_par_defaut(self.etudiant, self.note)
        super().save(*args, **kwargs)


class PropositionModification(models.Model):
    """
    Correction proposée par quelqu'un qui n'est PAS propriétaire d'une note
    (cf. anki_review.views._peut_editer_note) : le contenu proposé est
    stocké ICI, séparément, tant que le propriétaire (ou un prof) ne l'a
    pas explicitement acceptée — jamais appliqué directement à la Note.
    """

    class Statut(models.TextChoices):
        EN_ATTENTE = "en_attente", "En attente"
        ACCEPTEE = "acceptee", "Acceptée"
        REFUSEE = "refusee", "Refusée"

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="propositions")
    auteur = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="propositions_faites",
    )
    question = models.TextField(help_text="HTML autorisé, y compris <img src=\"...\">")
    reponse = models.TextField(help_text="HTML autorisé, y compris <img src=\"...\">")
    tags = models.CharField(max_length=300, blank=True)
    statut = models.CharField(max_length=10, choices=Statut.choices, default=Statut.EN_ATTENTE)
    cree_le = models.DateTimeField(auto_now_add=True)
    traitee_le = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-cree_le"]

    def __str__(self):
        return f"Proposition de {self.auteur} sur note {self.note_id} ({self.get_statut_display()})"

    def save(self, *args, **kwargs):
        self.question = nettoyer_html(self.question)
        self.reponse = nettoyer_html(self.reponse)
        super().save(*args, **kwargs)


class RegleRangement(models.Model):
    """« Les cartes qui viennent de ce paquet, je les range dans celui-là. »

    Posée quand on coche « se souvenir de ce choix » en récupérant des cartes : les prochaines
    cartes venant du même paquet d'origine (celui de leur auteur) sont rangées sans question dans
    `destination`. Ne vaut que pour l'avenir : rien n'est déplacé. Disparaît avec l'un ou l'autre
    des deux paquets s'il est supprimé."""

    etudiant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="regles_rangement"
    )
    origine = models.ForeignKey(Deck, on_delete=models.CASCADE, related_name="+")
    destination = models.ForeignKey(Deck, on_delete=models.CASCADE, related_name="+")
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("etudiant", "origine")]

    def __str__(self):
        return f"{self.etudiant} : {self.origine} → {self.destination}"


class Activite(models.Model):
    """
    Journal des événements d'un étudiant dans la partie Anki, pour la page
    Trafic réservée aux profs (cf. anki_review.views.trafic).

    Indispensable car Card ne garde que sa DERNIÈRE révision (champ
    derniere_revision, écrasé à chaque réponse) : sans ce journal, impossible
    de savoir combien de révisions ont eu lieu un jour donné. Il sert aussi
    pour les ajouts/récupérations, plutôt que de les déduire de Card.cree_le :
    une Card retirée par l'étudiant disparaîtrait des statistiques passées,
    et un transfert de propriété (cf. supprimer_note) changerait après coup
    une récupération en ajout.

    `carte` est en SET_NULL : l'événement reste compté même si la carte est
    retirée ensuite. `etudiant` est en CASCADE : un compte supprimé emporte
    son historique.
    """

    class Type(models.TextChoices):
        REVISION = "revision", "Révision"      # une réponse (Again/Hard/Good/Easy) = un événement
        AJOUT = "ajout", "Ajout"               # carte créée par l'étudiant dans l'éditeur (formulaire, miroir)
        RECUPERATION = "recuperation", "Récupération"  # carte partagée par un autre, ajoutée à sa révision
        IMPORT = "import", "Import"            # carte créée par import d'un fichier .apkg (une par carte)
        EXPORT = "export", "Export"            # carte exportée dans un fichier .apkg (une par carte)

    etudiant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="activites_anki"
    )
    type = models.CharField(max_length=15, choices=Type.choices)
    carte = models.ForeignKey(
        Card, on_delete=models.SET_NULL, null=True, blank=True, related_name="activites"
    )
    date = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-date"]
        indexes = [models.Index(fields=["date"])]

    def __str__(self):
        return f"{self.etudiant} — {self.get_type_display()} ({self.date:%d/%m %H:%M})"

    @classmethod
    def journaliser(cls, etudiant, type_activite, carte=None):
        return cls.objects.create(etudiant=etudiant, type=type_activite, carte=carte)


class AbonnementPush(models.Model):
    """Un appareil (navigateur) d'un étudiant qui a accepté les notifications.

    `endpoint`, `p256dh` et `auth` viennent tels quels de PushSubscription.toJSON()
    côté navigateur ; un même étudiant peut avoir plusieurs appareils. Une ligne est
    supprimée quand le service de notifications répond 404/410 (appareil désinscrit).
    """

    etudiant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="abonnements_push"
    )
    class Appli(models.TextChoices):
        ANKI = "anki", "Anki"
        CODEXO = "codexo", "Codexo"

    endpoint = models.TextField(unique=True)
    # Appli (et donc service worker) qui a créé l'abonnement : un message Anki ne part que
    # vers les abonnements Anki, un message Codexo vers les abonnements Codexo. db_default :
    # l'ancien code continue de fonctionner si on revient en arrière sans défaire la migration.
    appli = models.CharField(
        max_length=10, choices=Appli.choices, default=Appli.ANKI, db_default=Appli.ANKI
    )
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=200, blank=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Abonnement de {self.etudiant} ({self.cree_le:%d/%m/%Y})"


class PreferencesNotification(models.Model):
    """Réglages de notification d'un utilisateur (communs à tous ses appareils)."""

    etudiant = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="preferences_notification"
    )
    nouvelles_cartes = models.BooleanField(
        "nouvelles cartes partagées par le professeur", default=True
    )
    cartes_a_reviser = models.BooleanField("cartes à réviser", default=True)
    nouveaux_exercices = models.BooleanField("nouveaux exercices Codexo", default=True)
    # Envoyée tout de suite (pas avec le rappel hebdomadaire), au propriétaire de la carte.
    propositions = models.BooleanField("modifications proposées sur mes cartes", default=True)
    # Codexo, envoyées tout de suite : réponse d'un professeur à une demande d'aide de l'élève,
    # et (professeurs) nouvelle demande d'aide d'un élève.
    reponses_aide = models.BooleanField("réponses à mes demandes d'aide", default=True)
    demandes_aide = models.BooleanField("nouvelles demandes d'aide (professeurs)", default=True)
    demandes_mdp = models.BooleanField(
        "demandes de réinitialisation de mot de passe (professeurs)", default=True
    )
    # Identifiants des exercices visibles pour l'élève au dernier passage de la tâche
    # hebdomadaire : ceux qui n'y figurent pas sont « nouveaux » (créés, ou rendus visibles
    # pour sa classe depuis). None = pas encore de passage : le premier sert d'état de
    # départ, sans rien annoncer (sinon tout le catalogue passerait pour une nouveauté).
    exercices_connus = models.JSONField(null=True, blank=True)
    # Dernier passage de la tâche hebdomadaire sur cet étudiant (qu'il y ait eu un envoi
    # ou non) : évite un double envoi si la tâche est lancée deux fois, et délimite la
    # période des « nouvelles cartes ».
    dernier_passage = models.DateTimeField(null=True, blank=True)  # ancien envoi hebdomadaire, plus utilisé

    # Planification (tâche lancée toutes les heures, voir notifications.envoyer_planifie).
    # Jour : 0 = lundi … 6 = dimanche, 7 = tous les jours.
    JOURS = [(0, "lundi"), (1, "mardi"), (2, "mercredi"), (3, "jeudi"), (4, "vendredi"),
             (5, "samedi"), (6, "dimanche"), (7, "tous les jours")]
    TOUS_LES_JOURS = 7
    HEURES = [(h, f"{h} h") for h in range(7, 23)]
    jour_revisions = models.PositiveSmallIntegerField(choices=JOURS, default=6)
    heure_revisions = models.PositiveSmallIntegerField(choices=HEURES, default=18)
    dernier_rappel_revisions = models.DateTimeField(null=True, blank=True)
    dernier_envoi_nouvelles = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"Notifications de {self.etudiant}"

    @classmethod
    def pour(cls, etudiant):
        preferences, _ = cls.objects.get_or_create(etudiant=etudiant)
        return preferences
