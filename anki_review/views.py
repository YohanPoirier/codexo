import unicodedata
import uuid

from django.conf import settings
from django.contrib import messages
from django.core.files.storage import default_storage
from datetime import datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.http import JsonResponse, HttpResponseForbidden, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html

from .acces import login_required
from .forms import DeckForm, NoteForm
from . import decks as gestion_paquets
from .html_propre import EXTENSIONS_IMAGE_AUTORISEES
from .models import Activite, Card, Deck, Note, PropositionModification
from .sm2 import Reponse, appliquer, calculer_prochaine_etape
from .apkg_import import importer_apkg, analyser_apkg, libelle_destination, ErreurImportApkg
from .apkg_export import exporter_notes_apkg
from . import notifications, views_notifications


# Pseudo-matière pour les paquets sans matière assignée — affichés avec la
# même bande que les vraies matières plutôt qu'à part, pour la cohérence
# visuelle (Édition, Révision, Import/Export utilisent tous cette valeur).
VALEUR_SANS_MATIERE = "sans-matiere"
LIBELLE_SANS_MATIERE = "Sans matière"

TAILLE_IMAGE_MAX = 5 * 1024 * 1024  # 5 Mo

# Préfixe reconstitué côté affichage à partir du nom de fichier nu stocké
# dans les champs (voir anki_review/templatetags/anki_extras.py) — transmis
# au template pour que le JS de l'éditeur fasse la même reconstitution dans
# l'aperçu en direct.
PREFIXE_IMAGES_NOTES = f"{settings.MEDIA_URL}anki_review/notes/"

# Nombre d'autres cartes à voir avant qu'une carte répondue "Again" ne
# revienne dans la session en cours (comportement proche des "learning
# steps" d'Anki : une carte ratée revient vite, pas seulement à sa
# prochaine échéance SM-2 réelle).
SEUIL_REAPPARITION_SESSION = 3


def _cle_tri_texte(texte):
    """Clé de tri sans accents ni casse : « Électricité » se classe avant « Optique »."""
    decompose = unicodedata.normalize("NFD", texte)
    return "".join(c for c in decompose if unicodedata.category(c) != "Mn").casefold()


def _grouper_matieres(items, sommes=()):
    """Regroupe des éléments (dicts portant une clé "deck") en trois niveaux : matière, puis
    partie (sous-matière), puis paquet. Renvoie la liste des matières triées par libellé ; chacune
    est {"valeur", "libelle", "parties": [{"nom", "paquets", "nb", ...}], "paquets", "nb_paquets",
    ...}, où "paquets" ne contient que les paquets SANS partie. Les clés listées dans `sommes`
    (ex. "dues", "total") sont additionnées au niveau de la partie et de la matière. Les paquets
    sans matière forment la pseudo-matière « Sans matière » (à plat, sans parties)."""
    libelles = dict(Deck.Matiere.choices)
    rangs = gestion_paquets.rangs_parties()
    par_matiere = {}
    sans_matiere = []
    for item in items:
        deck = item["deck"]
        if deck.matiere:
            par_matiere.setdefault(deck.matiere, []).append(item)
        else:
            sans_matiere.append(item)

    def _totaux(elements):
        return {cle: sum(e.get(cle, 0) for e in elements) for cle in sommes}

    matieres = []
    for valeur, elements in par_matiere.items():
        par_partie = {}
        directs = []
        for item in elements:
            if item["deck"].partie:
                par_partie.setdefault(item["deck"].partie, []).append(item)
            else:
                directs.append(item)
        # Parties ordonnées par les professeurs d'abord (leur rang), puis les autres par ordre
        # alphabétique sans accents.
        parties = [
            {"nom": nom, "paquets": paquets, "nb": len(paquets), **_totaux(paquets)}
            for nom, paquets in sorted(par_partie.items(), key=lambda kv: (
                (valeur, kv[0]) not in rangs, rangs.get((valeur, kv[0]), 0), _cle_tri_texte(kv[0])))
        ]
        # Voisines affichées, pour les flèches ↑ ↓ de la page d'édition.
        for i, partie in enumerate(parties):
            partie["precedente"] = parties[i - 1]["nom"] if i > 0 else ""
            partie["suivante"] = parties[i + 1]["nom"] if i < len(parties) - 1 else ""
        matieres.append({
            "valeur": valeur, "libelle": libelles.get(valeur, valeur),
            "parties": parties, "paquets": directs, "nb_paquets": len(elements), **_totaux(elements),
        })
    matieres.sort(key=lambda m: m["libelle"])
    if sans_matiere:
        matieres.append({
            "valeur": VALEUR_SANS_MATIERE, "libelle": LIBELLE_SANS_MATIERE, "parties": [],
            "paquets": sans_matiere, "nb_paquets": len(sans_matiere), **_totaux(sans_matiere),
        })
    return matieres


def _decks_pour_selecteur(decks):
    """Paquets triés par matière puis nom, avec un libellé de matière
    précalculé sur chaque instance (attribut non stocké en base, juste
    pour le regroupement du <select> du formulaire de carte, cf. template
    ajouter_note.html) — "Sans matière" pour ceux qui n'en ont pas, même
    convention que le reste du site (VALEUR_SANS_MATIERE/LIBELLE_SANS_MATIERE).
    Quand le paquet a une partie, le libellé du groupe est « Matière › Partie »."""
    decks = list(decks.order_by("matiere", "partie", "nom"))
    libelles = dict(Deck.Matiere.choices)
    for deck in decks:
        deck.libelle_matiere = libelles.get(deck.matiere, "") or LIBELLE_SANS_MATIERE
        if deck.partie and deck.matiere:
            deck.libelle_matiere += f" › {deck.partie}"
    return decks


@login_required
def liste_decks(request):
    """Vue d'accueil de l'espace révision : les paquets ayant une matière
    sont regroupés dessous (dépliable, avec un bouton pour tout réviser
    d'un coup) ; les paquets sans matière restent à plat."""
    items = []
    for deck in gestion_paquets.mes_paquets(request.user).order_by("nom"):
        dues = Card.objects.filter(
            deck=deck,
            etudiant=request.user,
            suspendue=False,
            prochaine_revision__lte=timezone.now(),
        ).count()
        total = Card.objects.filter(deck=deck, etudiant=request.user).count()
        items.append({"deck": deck, "dues": dues, "total": total})

    matieres = _grouper_matieres(items, sommes=("dues", "total"))

    # Bandeau « modifications proposées » : sur les cartes dont il est propriétaire (toutes
    # pour le professeur, comme dans Édition où il les valide).
    propositions = PropositionModification.objects.filter(statut=PropositionModification.Statut.EN_ATTENTE)
    if not request.user.is_staff:
        propositions = propositions.filter(note__cree_par=request.user)

    return render(request, "anki_review/liste_decks.html", {
        "matieres": matieres,
        "nb_propositions": propositions.count(),
        **views_notifications.contexte_invitation(request.user),
    })


def _prochaine_carte_due(decks_qs, etudiant):
    return (
        Card.objects.filter(
            deck__in=decks_qs,
            etudiant=etudiant,
            suspendue=False,
            prochaine_revision__lte=timezone.now(),
        )
        .select_related("note")
        .order_by("prochaine_revision")
        .first()
    )


def _cle_file_apprentissage():
    return "anki_file_apprentissage"


def _lire_file_apprentissage(request):
    return request.session.get(_cle_file_apprentissage(), [])


def _ecrire_file_apprentissage(request, file):
    request.session[_cle_file_apprentissage()] = file
    request.session.modified = True


def _ajouter_a_la_file_apprentissage(request, carte_id):
    """Une carte répondue "Again" est ajoutée (ou remise à zéro si déjà
    présente) en tête de la file d'apprentissage — GLOBALE par étudiant,
    pas par paquet : une carte ratée dans "Optique" doit être vue comme
    ratée aussi si on la croise via "réviser toute la Physique"."""
    file = [e for e in _lire_file_apprentissage(request) if e["id"] != carte_id]
    file.append({"id": carte_id, "n": 0})
    _ecrire_file_apprentissage(request, file)


def _retirer_de_la_file_apprentissage(request, carte_id):
    file = [e for e in _lire_file_apprentissage(request) if e["id"] != carte_id]
    _ecrire_file_apprentissage(request, file)


def _faire_avancer_file_apprentissage(request, sauf_carte_id):
    file = _lire_file_apprentissage(request)
    for entree in file:
        if entree["id"] != sauf_carte_id:
            entree["n"] += 1
    _ecrire_file_apprentissage(request, file)


def _prochaine_carte(request, decks_qs, etudiant):
    """
    Détermine la prochaine carte à afficher, en combinant :
    - le planning SM-2 classique, restreint à `decks_qs` (le paquet seul,
      ou tous les paquets d'une même matière en mode "réviser la matière")
    - la file d'apprentissage GLOBALE de la session (cartes "Again" plus
      tôt, quel que soit le paquet) — mais on n'en propose une que si elle
      appartient bien à `decks_qs` ; les entrées d'autres paquets restent
      dans la file, en attente, sans être perdues.

    Une entrée n'est retirée DÉFINITIVEMENT de la file que si sa Card
    n'existe plus du tout (supprimée entretemps) — jamais simplement parce
    qu'elle est hors du scope de la session en cours.
    """
    deck_ids = set(decks_qs.values_list("id", flat=True))
    file_brute = _lire_file_apprentissage(request)

    file = []
    carte_apprentissage = None
    for entree in file_brute:
        carte = Card.objects.filter(id=entree["id"], etudiant=etudiant).select_related("note").first()
        if carte is None:
            continue  # supprimée entretemps : oubliée définitivement
        file.append(entree)
        if carte_apprentissage is None and entree["n"] >= SEUIL_REAPPARITION_SESSION and carte.deck_id in deck_ids:
            carte_apprentissage = carte

    if carte_apprentissage:
        return carte_apprentissage, file

    carte_due = _prochaine_carte_due(decks_qs, etudiant)
    if carte_due:
        return carte_due, file

    # Rien de dû dans ce scope, mais une carte en apprentissage de CE
    # scope attend peut-être encore sous le seuil : autant la montrer.
    for entree in file:
        carte = Card.objects.filter(
            id=entree["id"], etudiant=etudiant, deck_id__in=deck_ids
        ).select_related("note").first()
        if carte:
            return carte, file

    return None, file


def _formater_intervalle(jours: float) -> str:
    """Convertit un intervalle SM-2 (en jours) en texte court façon
    AnkiDroid : "<10 min"/"<19 h" pour les échéances proches (le "<" reflète
    l'arrondi vers le bas, comme fait Anki), valeur nue en jours/mois/ans
    au-delà — un préavis à la minute près n'a plus de sens à cette échelle."""
    minutes = jours * 24 * 60
    if minutes < 60:
        return f"<{max(1, round(minutes))} min"
    heures = minutes / 60
    if heures < 24:
        return f"<{max(1, round(heures))} h"
    if jours < 30:
        n = round(jours)
        return f"{n} j" if n != 1 else "1 j"
    mois = jours / 30
    if mois < 12:
        n = round(mois)
        return f"{n} mois" if n != 1 else "1 mois"
    ans = jours / 365
    n = round(ans)
    return f"{n} an{'s' if n != 1 else ''}"


def _traiter_revision(request, decks_qs, titre, nom_url_action, args_url_action):
    """
    Logique commune à l'écran de révision, qu'il porte sur UN paquet ou sur
    TOUS les paquets d'une même matière à la fois (cf. reviser et
    reviser_matiere) — seule `decks_qs` change entre les deux cas.
    """
    # Clé de session pour le compteur de progression (cf. plus bas) — une
    # par "portée" de révision (paquet ou matière précis), pour ne pas
    # mélanger la progression de deux sessions différentes.
    cle_progres = "anki_progres_" + "-".join(str(a) for a in args_url_action)

    if request.method == "POST":
        carte = get_object_or_404(Card, id=request.POST["carte_id"], etudiant=request.user)
        reponse = request.POST.get("reponse")
        # « Version » de la carte telle qu'elle était affichée : si elle a déjà été répondue
        # entre-temps (double appui, requête rejouée par le réseau mobile, deuxième onglet),
        # la date de prochaine révision a changé et cette réponse est ignorée au lieu de
        # faire avancer SM-2 une seconde fois. Absent (page ouverte avant la mise à jour) :
        # la réponse est acceptée comme avant.
        version_affichee = request.POST.get("version")
        deja_repondue = bool(version_affichee) and version_affichee != carte.prochaine_revision.isoformat()
        if not deja_repondue and reponse in (Reponse.AGAIN, Reponse.HARD, Reponse.GOOD, Reponse.EASY):
            etait_en_apprentissage = any(e["id"] == carte.id for e in _lire_file_apprentissage(request))
            appliquer(carte, reponse)
            carte.save()
            # Une réponse = une révision dans le journal (page Trafic), y
            # compris quand la même carte ratée revient dans la session.
            Activite.journaliser(request.user, Activite.Type.REVISION, carte)
            if not etait_en_apprentissage:
                # Une carte ordinaire vient d'être traitée : les cartes ratées en attente
                # se rapprochent d'un cran de leur réapparition. (Compté ici, à la réponse,
                # et non à l'affichage : recharger la page ne doit pas les faire avancer.)
                _faire_avancer_file_apprentissage(request, sauf_carte_id=carte.id)
            if reponse == Reponse.AGAIN:
                _ajouter_a_la_file_apprentissage(request, carte.id)
            else:
                _retirer_de_la_file_apprentissage(request, carte.id)
            request.session[cle_progres] = request.session.get(cle_progres, 0) + 1
        return redirect(reverse(nom_url_action, args=args_url_action))

    carte, file = _prochaine_carte(request, decks_qs, request.user)
    _ecrire_file_apprentissage(request, file)

    if carte is None:
        request.session.pop(cle_progres, None)
        return render(request, "anki_review/session_terminee.html", {"titre_paquet": titre})

    ids_apprentissage = [e["id"] for e in file]
    # Une carte ratée qui est AUSSI échue est déjà dans le décompte ci-dessous : on ne la
    # compte pas une seconde fois.
    nb_apprentissage_scope = (
        Card.objects.filter(id__in=ids_apprentissage, deck__in=decks_qs)
        .exclude(suspendue=False, prochaine_revision__lte=timezone.now())
        .count()
    )
    restantes = Card.objects.filter(
        deck__in=decks_qs, etudiant=request.user, suspendue=False,
        prochaine_revision__lte=timezone.now(),
    ).count() + nb_apprentissage_scope

    # Progression réelle (traitées / total) — pas de "total de session" figé
    # à l'avance, puisque les échecs (Again) remettent une carte dans le
    # lot : "traites" est juste un compteur qui grandit à chaque réponse.
    traites = request.session.get(cle_progres, 0)
    total_session = traites + restantes
    pourcentage = round(traites / total_session * 100) if total_session else 0

    intervalles = {
        reponse: _formater_intervalle(calculer_prochaine_etape(carte, reponse).intervalle_jours)
        for reponse in (Reponse.AGAIN, Reponse.HARD, Reponse.GOOD, Reponse.EASY)
    }

    return render(
        request, "anki_review/reviser.html",
        {
            "titre_paquet": titre, "carte": carte, "note": carte.note, "restantes": restantes,
            "pourcentage": pourcentage, "intervalles": intervalles,
        },
    )


@login_required
def reviser(request, deck_slug):
    """Écran de révision plein écran pour UN paquet précis."""
    deck = get_object_or_404(gestion_paquets.mes_paquets(request.user), slug=deck_slug)
    return _traiter_revision(
        request, Deck.objects.filter(pk=deck.pk), deck.nom,
        "anki_review:reviser", [deck_slug],
    )


@login_required
def reviser_matiere(request, matiere):
    """Écran de révision plein écran pour TOUS les paquets d'une matière à
    la fois — pas un vrai paquet Anki, juste un regroupement pour la
    révision (cf. discussion : chaque carte reste dans son paquet réel).
    `matiere` peut aussi être la pseudo-matière "sans-matiere" (paquets
    sans matière assignée, regroupés pour la cohérence visuelle)."""
    if matiere == VALEUR_SANS_MATIERE:
        decks = gestion_paquets.mes_paquets(request.user).filter(matiere="")
        libelle = LIBELLE_SANS_MATIERE
    else:
        decks = gestion_paquets.mes_paquets(request.user).filter(matiere=matiere)
        libelle = dict(Deck.Matiere.choices).get(matiere, matiere)
    if not decks.exists():
        messages.error(request, "Aucun paquet pour cette matière.")
        return redirect("anki_review:liste_decks")
    return _traiter_revision(request, decks, libelle, "anki_review:reviser_matiere", [matiere])


@login_required
def reviser_partie(request, matiere, partie):
    """Révision de TOUS les paquets (chapitres) d'une partie d'une matière, comme
    reviser_matiere mais restreinte à une sous-matière."""
    decks = gestion_paquets.mes_paquets(request.user).filter(matiere=matiere, partie=partie)
    if not decks.exists():
        messages.error(request, "Aucun paquet pour cette partie.")
        return redirect("anki_review:liste_decks")
    libelle = f"{dict(Deck.Matiere.choices).get(matiere, matiere)} › {partie}"
    return _traiter_revision(request, decks, libelle, "anki_review:reviser_partie", [matiere, partie])


@login_required
def edition_accueil(request):
    """
    Page d'accueil de l'espace Édition : liste des paquets VISIBLES par
    l'utilisateur, chacun avec ses cartes chargées pour un dépliage inline.
    Les paquets ayant une matière sont regroupés sous celle-ci (dépliable
    elle aussi, sans retrait supplémentaire — seule la couleur de bordure
    distingue les niveaux) ; les paquets sans matière restent à plat.

    Pour un étudiant, "mes cartes" veut dire : celles qu'il a personnellement
    dans sa révision (créées par lui OU récupérées ailleurs) — une note
    n'étant plus dupliquée, "récupérer" ne fait plus que créer une Card sur
    la note déjà existante (cf. ajouter_carte_partagee), donc "cards__etudiant"
    est le bon critère, pas "cree_par" qui ne désigne plus que le
    propriétaire d'origine. Le filtre (?mes=1) n'a de sens que pour le prof,
    qui voit tout par défaut.

    Les PROPOSITIONS DE MODIFICATION en attente sur les notes dont cet
    utilisateur est propriétaire (ou toutes, pour le prof) sont mises en
    avant tout en haut de la page, à valider (cf. voir_proposition).
    """
    filtre_mes = True if not request.user.is_staff else request.GET.get("mes") == "1"

    if request.user.is_staff:
        propositions = PropositionModification.objects.filter(
            statut=PropositionModification.Statut.EN_ATTENTE
        ).select_related("note", "note__cree_par", "auteur")
    else:
        propositions = PropositionModification.objects.filter(
            statut=PropositionModification.Statut.EN_ATTENTE, note__cree_par=request.user,
        ).select_related("note", "auteur")

    # Chacun voit SES paquets et les cartes qu'il y a rangées. Le professeur, qui modère, voit en
    # plus (sauf avec « mes cartes ») les paquets de ses élèves, avec les cartes de leurs auteurs.
    if request.user.is_staff and not filtre_mes:
        decks = gestion_paquets.paquets_a_moderer().order_by("nom")
    else:
        decks = gestion_paquets.mes_paquets(request.user).order_by("nom")
    items = []
    for deck in decks:
        if request.user.is_staff and not filtre_mes:
            notes = list(deck.notes.select_related("cree_par", "deck").order_by("id"))
        else:
            notes = list(
                gestion_paquets.notes_du_paquet(request.user, deck).select_related("cree_par", "deck").order_by("id")
            )
        items.append({"deck": deck, "notes": notes})

    matieres = _grouper_matieres(items)

    return render(request, "anki_review/edition_accueil.html", {
        "matieres": matieres, "filtre_mes": filtre_mes, "propositions": propositions,
    })


@login_required
def deplacer_partie(request, matiere):
    """Monte ou descend une partie d'un cran dans sa matière (POST : `partie` et la voisine
    `voisine` avec laquelle elle échange sa place, telle qu'affichée). Réservé aux professeurs ;
    l'ordre est commun à tous."""
    if request.method != "POST" or not request.user.is_staff:
        return HttpResponseForbidden()
    partie = request.POST.get("partie", "")
    voisine = request.POST.get("voisine", "")
    if not gestion_paquets.echanger_parties(matiere, partie, voisine, _cle_tri_texte):
        messages.error(request, "Cette partie n'a pas pu être déplacée.")
    return redirect(request.POST.get("retour") if request.POST.get("retour", "").startswith("/anki/") else "anki_review:edition")


@login_required
def edition_deck(request, deck_slug):
    """
    Liste des cartes d'un paquet précis. Un paquet est
    PERSONNEL : 404 s'il appartient à quelqu'un d'autre (sauf pour le professeur, qui modère) ;
    les NOTES à l'intérieur sont celles que l'on y a rangées (celles de leurs auteurs, pour le prof).
    """
    if request.user.is_staff:
        deck = get_object_or_404(gestion_paquets.paquets_a_moderer(), slug=deck_slug)
        notes = list(deck.notes.select_related("cree_par").order_by("id"))
    else:
        deck = get_object_or_404(gestion_paquets.mes_paquets(request.user), slug=deck_slug)
        notes = list(gestion_paquets.notes_du_paquet(request.user, deck).select_related("cree_par").order_by("id"))
    return render(request, "anki_review/edition_deck.html", {"deck": deck, "notes": notes})


def _peut_editer_deck(user, deck):
    """Le prof peut tout modifier ; un étudiant ne peut modifier/supprimer
    que les paquets qu'il a lui-même créés."""
    return user.is_staff or deck.cree_par_id == user.id


def _parties_existantes(user):
    """Parties déjà utilisées par les paquets de `user`, par matière : proposées dans le
    formulaire de paquet (choisir une partie existante, ou en taper une nouvelle). Renvoie
    {matière: [parties triées]}."""
    resultat = {}
    paires = (
        gestion_paquets.mes_paquets(user).exclude(partie="").exclude(matiere="")
        .values_list("matiere", "partie").distinct()
    )
    for matiere, partie in paires:
        resultat.setdefault(matiere, set()).add(partie)
    return {m: sorted(p, key=_cle_tri_texte) for m, p in resultat.items()}


@login_required
def ajouter_deck(request):
    """Création ou modification d'un paquet (même template, même vue) —
    ouvert à tout utilisateur connecté. Le slug est généré automatiquement
    à partir du nom à la création (cf. DeckForm.save), inchangé en
    modification.

    Un paquet est personnel : lui seul (et le professeur, qui modère) le voit.
    """
    if request.method == "POST":
        form = DeckForm(request.POST)
        if form.is_valid():
            deck = form.save(commit=False)
            deck.cree_par = request.user
            deck.save()
            messages.success(request, f"Paquet « {deck.nom} » créé.")
            return redirect("anki_review:edition")
    else:
        form = DeckForm()

    return render(request, "anki_review/ajouter_deck.html", {
        "form": form, "parties_existantes": _parties_existantes(request.user)})


@login_required
def modifier_deck(request, deck_id):
    deck = get_object_or_404(Deck, id=deck_id)
    if not _peut_editer_deck(request.user, deck):
        return HttpResponseForbidden("Tu ne peux modifier que les paquets que tu as créés.")

    if request.method == "POST":
        form = DeckForm(request.POST, instance=deck)
        if form.is_valid():
            form.save()
            messages.success(request, f"Paquet « {deck.nom} » mis à jour.")
            return redirect("anki_review:edition")
    else:
        form = DeckForm(instance=deck)

    return render(request, "anki_review/ajouter_deck.html", {
        "form": form, "deck": deck, "parties_existantes": _parties_existantes(request.user)})


@login_required
def supprimer_deck(request, deck_id):
    """Suppression d'un paquet — POST uniquement (déclenché par un petit
    formulaire avec confirmation JS, cf. _edition_paquet.html).

    Un paquet est personnel : le supprimer retire MES cartes de ma révision, sans priver personne
    d'une carte qu'il utilise (la propriété de chacune passe au plus ancien détenteur restant, ou
    la carte est supprimée si plus personne ne l'a). Le professeur, lui, modère : il supprime le
    paquet avec les cartes que leur auteur y a rangées, pour tout le monde."""
    deck = get_object_or_404(Deck, id=deck_id)
    if not _peut_editer_deck(request.user, deck):
        return HttpResponseForbidden("Tu ne peux supprimer que tes propres paquets.")
    if request.method == "POST":
        nom = deck.nom
        if request.user.is_staff:
            for note in list(Note.objects.filter(deck=deck)):
                miroir_id = note.note_miroir_id
                note.delete()
                if miroir_id:
                    Note.objects.filter(pk=miroir_id).delete()
            deck.delete()
            messages.success(request, f"Paquet « {nom} » supprimé.")
            return redirect("anki_review:edition")

        for carte in list(Card.objects.filter(deck=deck, etudiant=deck.cree_par_id).select_related("note")):
            _retirer_de_ma_revision(carte, deck.cree_par)
        deck.delete()
        messages.success(request, f"Paquet « {nom} » supprimé. Ses cartes ont été retirées de ta révision.")
    return redirect("anki_review:edition")


def _creer_notes_depuis_formulaire(form, utilisateur):
    """
    Crée une ou deux Note à partir d'un formulaire NoteForm validé, selon
    le type de carte choisi (cf. NoteForm.CHOIX_TYPE_CARTE) :
    - normal : une seule note, telle quelle ;
    - double : la note telle quelle + son inverse (verso devient recto),
      vraiment liées entre elles (cf. Note.note_miroir/save).

    Renvoie la liste des Note créées (une ou deux).
    """
    type_carte = form.cleaned_data.get("type_carte") or NoteForm.TYPE_NORMAL
    deck = form.cleaned_data["deck"]
    question = form.cleaned_data["question"]
    reponse = form.cleaned_data["reponse"]
    tags = form.cleaned_data.get("tags", "")

    def _note(q, r):
        return Note.objects.create(
            guid=uuid.uuid4(), deck=deck, question=q, reponse=r,
            tags=tags, cree_par=utilisateur, partagee_avec_classe=False,
        )

    notes = [_note(question, reponse)]

    if type_carte == NoteForm.TYPE_DOUBLE:
        notes.append(_note(reponse, question))
        # Vrai lien entre les deux moitiés (cf. Note.note_miroir/save) :
        # modifier l'une répercutera automatiquement sur l'autre ensuite.
        notes[0].note_miroir = notes[1]
        notes[1].note_miroir = notes[0]
        notes[0].save()
        notes[1].save()

    return notes


def _creer_miroir_pour_note_existante(form, note, deck):
    """
    Bascule Normal -> Double pendant la MODIFICATION d'une note déjà
    existante : enregistre la note avec le contenu tel que soumis dans le
    formulaire, crée sa carte miroir (inversée) et les lie (cf.
    Note.note_miroir/save).

    La carte miroir appartient au même propriétaire que `note` (pas
    forcément la personne qui modifie — le prof peut éditer la carte d'un
    étudiant) et reçoit sa propre Card pour ce même propriétaire.
    """
    question = form.cleaned_data["question"]
    reponse = form.cleaned_data["reponse"]
    tags = form.cleaned_data.get("tags", "")

    note.deck = deck
    note.question = question
    note.reponse = reponse
    note.tags = tags

    miroir = Note.objects.create(
        guid=uuid.uuid4(), deck=deck, question=reponse, reponse=question,
        tags=tags, cree_par=note.cree_par, partagee_avec_classe=note.partagee_avec_classe,
        partagee_le=note.partagee_le,
    )
    if note.cree_par_id:
        carte_miroir, cree = Card.objects.get_or_create(
            note=miroir, etudiant=note.cree_par,
            defaults={"deck": gestion_paquets.paquet_par_defaut(note.cree_par, miroir)})
        if cree:
            Activite.journaliser(note.cree_par, Activite.Type.AJOUT, carte_miroir)

    note.note_miroir = miroir
    miroir.note_miroir = note
    note.save()
    miroir.save()


@login_required
def ajouter_note(request):
    """
    Création d'une note — ouverte à tout utilisateur connecté (prof ou
    étudiant). Une carte créée par un étudiant est privée par défaut
    (partagee_avec_classe=False) et reçoit immédiatement sa propre Card,
    pour apparaître aussitôt dans sa révision. Selon le type de carte
    choisi, une ou deux notes sont créées (cf. _creer_notes_depuis_formulaire).
    """
    deck_prerempli = request.GET.get("deck")
    decks_visibles = gestion_paquets.mes_paquets(request.user)

    if request.method == "POST":
        form = NoteForm(request.POST)
        form.fields["deck"].queryset = decks_visibles
        if form.is_valid():
            notes = _creer_notes_depuis_formulaire(form, request.user)
            for note in notes:
                carte, cree = Card.objects.get_or_create(
                    note=note, etudiant=request.user, defaults={"deck": note.deck})
                if cree:
                    Activite.journaliser(request.user, Activite.Type.AJOUT, carte)
            messages.success(request, f"{len(notes)} carte{'s' if len(notes) > 1 else ''} ajoutée{'s' if len(notes) > 1 else ''}.")
            # Retour sur le même formulaire, paquet pré-rempli, pour
            # enchaîner facilement l'ajout de plusieurs cartes de suite.
            url = reverse("anki_review:ajouter_note")
            return redirect(f"{url}?deck={notes[0].deck.slug}")
    else:
        initial = {}
        if deck_prerempli:
            deck = decks_visibles.filter(slug=deck_prerempli).first()
            if deck:
                initial["deck"] = deck.pk
        form = NoteForm(initial=initial)
        form.fields["deck"].queryset = decks_visibles

    return render(request, "anki_review/ajouter_note.html", {
        "form": form, "decks": _decks_pour_selecteur(decks_visibles), "media_notes_prefix": PREFIXE_IMAGES_NOTES,
        "retour_url": reverse("anki_review:edition"),
    })


@login_required
def modifier_note(request, note_id):
    """
    Modification d'une note.
    - Propriétaire (ou prof) : modification DIRECTE, comme avant.
    - Quelqu'un d'autre qui a cette carte dans sa révision : ce qu'il
      soumet devient une PropositionModification en attente, jamais
      appliqué à la note elle-même — c'est au propriétaire de l'accepter
      ou non (cf. voir_proposition).
    Dans tous les cas, le « Paquet » choisi est MON paquet pour cette carte : changer de paquet
    ne touche que mon rangement (et celui de l'auteur, pour l'auteur lui-même).
    """
    note = get_object_or_404(Note, id=note_id)
    peut_direct = _peut_editer_directement(request.user, note)
    peut_proposer = _peut_proposer_modification(request.user, note)
    if not peut_direct and not peut_proposer:
        return HttpResponseForbidden("Tu n'as pas cette carte dans ta révision.")
    mes_decks = gestion_paquets.mes_paquets(request.user)
    ma_carte = Card.objects.filter(note=note, etudiant=request.user).first()
    est_auteur = note.cree_par_id == request.user.id

    def preparer(form):
        form.fields["deck"].queryset = mes_decks
        if ma_carte is None:
            # Le professeur qui modère la carte d'un élève ne la range pas chez lui.
            del form.fields["deck"]
        return form

    def appliquer_paquet(form):
        deck = form.cleaned_data.get("deck")
        if deck is not None:
            cibles = [note] + ([note.note_miroir] if note.note_miroir_id else [])
            gestion_paquets.changer_de_paquet(request.user, cibles, deck)

    if request.method == "POST":
        form = preparer(NoteForm(request.POST, instance=note))
        if peut_direct:
            if form.is_valid():
                ancien_miroir_id = note.note_miroir_id
                nouveau_type = form.cleaned_data.get("type_carte") or NoteForm.TYPE_NORMAL
                deck_auteur = form.cleaned_data.get("deck") if est_auteur else note.deck

                if nouveau_type == NoteForm.TYPE_NORMAL and ancien_miroir_id:
                    # Double -> Normal : supprime la carte liée (et sa
                    # progression de révision, cf. Card.note en CASCADE).
                    form.save()
                    Note.objects.filter(pk=ancien_miroir_id).delete()
                    note.refresh_from_db()
                elif nouveau_type != NoteForm.TYPE_NORMAL and not ancien_miroir_id:
                    # Normal -> Double : crée la carte miroir à la volée.
                    _creer_miroir_pour_note_existante(form, note, deck_auteur)
                else:
                    form.save()

                appliquer_paquet(form)
                messages.success(request, "Carte mise à jour.")
                return redirect("anki_review:edition")
        else:
            # Pas propriétaire : seul le CONTENU (question/réponse/tags) est
            # retenu — le type de carte reste celui du propriétaire, une
            # proposition ne porte que sur le contenu. Le paquet choisi, lui, est le mien.
            if form.is_valid():
                proposition = PropositionModification.objects.create(
                    note=note, auteur=request.user,
                    question=form.cleaned_data["question"],
                    reponse=form.cleaned_data["reponse"],
                    tags=form.cleaned_data.get("tags", ""),
                )
                appliquer_paquet(form)
                notifications.prevenir_proposition(proposition)
                messages.success(request, "Ta proposition de modification a été envoyée au propriétaire de la carte.")
                return redirect("anki_review:edition")
    else:
        initial = {"deck": ma_carte.deck_id} if ma_carte else {}
        if peut_direct:
            initial["type_carte"] = NoteForm.TYPE_DOUBLE if note.note_miroir_id else NoteForm.TYPE_NORMAL
        form = preparer(NoteForm(instance=note, initial=initial))

    return render(
        request, "anki_review/ajouter_note.html",
        {"form": form, "decks": _decks_pour_selecteur(mes_decks), "note": note, "media_notes_prefix": PREFIXE_IMAGES_NOTES,
         "retour_url": reverse("anki_review:edition"), "mode_proposition": not peut_direct,
         "choix_paquet": ma_carte is not None}
    )


@login_required
def supprimer_note(request, note_id):
    """
    Retrait d'une note.
    - Le prof supprime réellement la note (pour tout le monde) — pouvoir de
      modération déjà établi, inchangé ici.
    - Pour tout le monde d'autre : ça ne retire QUE sa propre Card (la note
      disparaît juste de SA révision, pas de celle des autres). Si c'était
      le PROPRIÉTAIRE, la propriété passe au détenteur restant le plus
      ancien (cf. Card.cree_le) ; s'il ne reste plus personne, la note est
      alors vraiment supprimée (plus aucune Card dessus, elle ne sert plus
      à rien).
    Une carte réversible entraîne aussi la suppression de sa carte miroir
    quand la note elle-même disparaît (les deux forment une seule paire
    conceptuelle, cf. Note.note_miroir) — pas quand c'est un simple retrait
    de Card, qui laisse la note (et son miroir) intacts pour les autres.
    """
    note = get_object_or_404(Note, id=note_id)
    carte_utilisateur = Card.objects.filter(note=note, etudiant=request.user).first()
    if not request.user.is_staff and not carte_utilisateur:
        return HttpResponseForbidden("Tu n'as pas cette carte dans ta révision.")

    if request.method == "POST":
        if request.user.is_staff:
            miroir_id = note.note_miroir_id
            note.delete()
            if miroir_id:
                Note.objects.filter(pk=miroir_id).delete()
            messages.success(request, "Carte supprimée pour tout le monde.")
        else:
            etait_proprietaire = note.cree_par_id == request.user.id
            note_supprimee = _retirer_de_ma_revision(carte_utilisateur, request.user)
            if not etait_proprietaire:
                messages.success(request, "Carte retirée de ta révision.")
            elif note_supprimee:
                messages.success(request, "Carte retirée — plus personne ne l'avait, elle a été supprimée.")
            else:
                nouveau = Note.objects.get(pk=note.pk).cree_par
                messages.success(
                    request,
                    f"Carte retirée de ta révision. Comme tu en étais propriétaire, "
                    f"{nouveau} en devient propriétaire.",
                )
    return redirect("anki_review:edition")


@login_required
def uploader_image(request):
    """
    Reçoit une image (drag/drop ou sélection de fichier) depuis l'éditeur,
    la stocke sur disque (MEDIA_ROOT), et renvoie son URL en JSON pour que
    le JS l'insère dans le champ texte sous forme de balise <img>.

    Ouvert à tout utilisateur connecté (pas seulement is_staff) : les
    étudiants créent aussi leurs propres cartes personnelles, avec images.

    Volontairement séparé de la sauvegarde de la note : l'image est utile
    immédiatement pour la prévisualisation, avant même que le formulaire
    ne soit soumis.
    """
    if request.method != "POST" or "image" not in request.FILES:
        return JsonResponse({"erreur": "Aucune image reçue."}, status=400)

    fichier = request.FILES["image"]
    extension = "." + fichier.name.rsplit(".", 1)[-1].lower() if "." in fichier.name else ""

    if extension not in EXTENSIONS_IMAGE_AUTORISEES:
        return JsonResponse({"erreur": "Format d'image non autorisé."}, status=400)
    if fichier.size > TAILLE_IMAGE_MAX:
        return JsonResponse({"erreur": "Image trop volumineuse (5 Mo max)."}, status=400)

    nom_fichier = f"anki_review/notes/{uuid.uuid4().hex}{extension}"
    chemin_sauvegarde = default_storage.save(nom_fichier, fichier)
    return JsonResponse({"url": default_storage.url(chemin_sauvegarde)})


def _peut_editer_directement(user, note):
    """Modification DIRECTE (appliquée tout de suite à la note, visible par
    tout le monde) : réservée au propriétaire, ou au prof (droit de
    modération déjà établi). Sert aussi pour partager/départager une note."""
    return user.is_staff or note.cree_par_id == user.id


def _peut_proposer_modification(user, note):
    """Sinon, si la carte est dans sa révision (il l'a créée à l'origine ou
    récupérée ailleurs), il peut PROPOSER une correction — jamais modifier
    directement (cf. PropositionModification, à valider par le
    propriétaire)."""
    if _peut_editer_directement(user, note):
        return False
    return note.cards.filter(etudiant=user).exists()


def _peut_retirer_note(user, note):
    """Qui peut déclencher "supprimer" : le prof (suppression réelle, pour
    tout le monde — modération) ou quiconque a cette carte dans sa révision
    (simple retrait de SA carte, cf. supprimer_note pour le détail)."""
    return user.is_staff or note.cards.filter(etudiant=user).exists()


@login_required
def import_export_accueil(request):
    """Page d'accueil : deux façons d'importer/exporter des cartes — un
    fichier .apkg, ou un partage direct entre étudiants."""
    return render(request, "anki_review/import_export_accueil.html")


CLE_SESSION_APKG = "import_apkg_temp"
PREFIXE_APKG_TEMP = "anki_review/import_temp/"


def _chemin_apkg_temporaire(request):
    """Chemin du .apkg en attente de confirmation pour CET utilisateur (lu dans sa session,
    jamais dans le formulaire), ou None s'il n'y en a pas ou s'il a disparu."""
    chemin = request.session.get(CLE_SESSION_APKG)
    if (
        not isinstance(chemin, str)
        or not chemin.startswith(PREFIXE_APKG_TEMP)
        or not chemin.endswith(".apkg")
        or ".." in chemin
        or not default_storage.exists(chemin)
    ):
        return None
    return chemin


def _oublier_apkg_temporaire(request):
    chemin = _chemin_apkg_temporaire(request)
    if chemin:
        default_storage.delete(chemin)
    request.session.pop(CLE_SESSION_APKG, None)


def _decks_pour_export(utilisateur):
    """Mes paquets avec, pour chacun, les cartes que j'ai le droit d'exporter : les miennes et
    celles du professeur (pas celles que d'autres élèves m'ont partagées)."""
    decks_pour_export = {}
    for deck in gestion_paquets.mes_paquets(utilisateur).order_by("nom"):
        notes = gestion_paquets.notes_du_paquet(utilisateur, deck)
        if not utilisateur.is_staff:
            notes = notes.filter(Q(cree_par__isnull=True) | Q(cree_par__is_staff=True) | Q(cree_par=utilisateur))
        notes = list(notes.order_by("id"))
        if notes:
            decks_pour_export[deck] = notes
    return decks_pour_export


@login_required
def import_export_fichier(request):
    """Import/export via fichier .apkg (Anki) — page d'accueil : formulaire
    d'upload (mène à l'écran de sélection) + liste des paquets exportables
    (chacun dépliable pour choisir les cartes à exporter)."""
    erreur = None
    if request.method == "POST" and "fichier" in request.FILES:
        fichier = request.FILES["fichier"]
        _oublier_apkg_temporaire(request)  # un éventuel import précédent jamais confirmé
        chemin_temp = default_storage.save(f"anki_review/import_temp/{uuid.uuid4().hex}.apkg", fichier)
        try:
            paquets, nb_cloze = analyser_apkg(default_storage.open(chemin_temp))
        except ErreurImportApkg as e:
            default_storage.delete(chemin_temp)
            erreur = str(e)
        else:
            # Le chemin reste côté serveur (session) : il n'est PAS renvoyé au navigateur,
            # sinon l'utilisateur pourrait le remplacer par un autre fichier à supprimer.
            request.session[CLE_SESSION_APKG] = chemin_temp
            return render(request, "anki_review/import_apkg_selection.html",
                          _contexte_selection_import(request.user, paquets, nb_cloze))

    decks_pour_export = _decks_pour_export(request.user)

    return render(request, "anki_review/import_export_fichier.html", {
        "erreur": erreur, "decks_pour_export": decks_pour_export,
    })


def _contexte_selection_import(user, paquets, nb_cloze):
    """Contexte de l'écran de sélection : chaque paquet du fichier reçoit un numéro (clé des
    champs du formulaire), et on fournit mes paquets existants + les matières pour le choix
    de destination."""
    for i, paquet in enumerate(paquets, start=1):
        paquet["numero"] = i
    mes_decks = _decks_pour_selecteur(gestion_paquets.mes_paquets(user))
    for deck in mes_decks:
        # Chemin complet, lisible tel quel dans le menu : « Physique › Électricité › C1 - Bases ».
        deck.chemin = libelle_destination(deck.matiere, deck.partie, deck.nom)
    return {
        "paquets": paquets, "nb_cloze": nb_cloze,
        "mes_decks": mes_decks,
        "matieres": Deck.Matiere.choices,
        "parties_par_matiere": _parties_existantes(user),
    }


def _lire_destinations(request):
    """Lit les destinations choisies sur l'écran de sélection :
    champs dest_<n> ("defaut" | "deck:<id>" | "nouveau"), nom_deck_<n> (nom du paquet dans le
    fichier), et pour "nouveau" : nom_<n>, matiere_<n>, partie_<n>.
    Renvoie ({nom du paquet du fichier: destination}, message d'erreur ou None)."""
    destinations = {}
    for cle, valeur in request.POST.items():
        if not cle.startswith("dest_"):
            continue
        n = cle[len("dest_"):]
        nom_fichier = request.POST.get(f"nom_deck_{n}", "")
        if not nom_fichier or valeur == "defaut":
            continue
        if valeur.startswith("deck:"):
            try:
                deck_id = int(valeur[len("deck:"):])
            except ValueError:
                return {}, "Destination invalide."
            if not gestion_paquets.mes_paquets(request.user).filter(id=deck_id).exists():
                return {}, "Un des paquets choisis comme destination n'existe pas."
            destinations[nom_fichier] = {"deck_id": deck_id}
        elif valeur == "nouveau":
            nom = " ".join(request.POST.get(f"nom_{n}", "").split())
            partie = " ".join(request.POST.get(f"partie_{n}", "").split())
            if not nom:
                return {}, f"Donne un nom au nouveau paquet pour « {nom_fichier} »."
            if "/" in partie or "::" in partie:
                return {}, "La partie ne peut contenir ni « / » ni « :: »."
            destinations[nom_fichier] = {"nouveau": {
                "nom": nom, "partie": partie, "matiere": request.POST.get(f"matiere_{n}", ""),
            }}
        else:
            return {}, "Destination invalide."
    return destinations, None


@login_required
def import_apkg_confirmer(request):
    """Deuxième temps de l'import : ne retient que les notes cochées sur
    l'écran de sélection, puis nettoie le fichier temporaire."""
    if request.method != "POST":
        return redirect("anki_review:import_export_fichier")

    chemin_temp = _chemin_apkg_temporaire(request)
    guids = set(request.POST.getlist("notes"))
    resultat = None
    erreur = None

    if not chemin_temp:
        erreur = "Le fichier temporaire a expiré, réimporte-le."
    elif not guids:
        erreur = "Aucune carte cochée — rien à importer."
    else:
        destinations, erreur = _lire_destinations(request)

    if chemin_temp and guids and erreur:
        # Choix de destination invalide : on réaffiche l'écran de sélection (le fichier
        # temporaire est conservé), au lieu d'obliger à tout réimporter.
        try:
            paquets, nb_cloze = analyser_apkg(default_storage.open(chemin_temp))
        except ErreurImportApkg as e:
            _oublier_apkg_temporaire(request)
            erreur = str(e)
        else:
            contexte = _contexte_selection_import(request.user, paquets, nb_cloze)
            contexte["erreur"] = erreur
            return render(request, "anki_review/import_apkg_selection.html", contexte)
    elif chemin_temp and guids:
        try:
            resultat = importer_apkg(default_storage.open(chemin_temp), request.user,
                                     guids_selectionnes=guids, destinations=destinations)
        except ErreurImportApkg as e:
            erreur = str(e)
        finally:
            _oublier_apkg_temporaire(request)

    decks_pour_export = _decks_pour_export(request.user)

    return render(request, "anki_review/import_export_fichier.html", {
        "resultat": resultat, "erreur": erreur, "decks_pour_export": decks_pour_export,
    })


@login_required
def exporter_apkg_selection(request):
    """Génère et propose en téléchargement un .apkg contenant les notes
    cochées sur la page Import/Export — potentiellement réparties sur
    plusieurs paquets, chacun devenant son propre paquet dans le fichier."""
    if request.method != "POST":
        return redirect("anki_review:import_export_fichier")

    ids_notes = request.POST.getlist("notes")
    if not ids_notes:
        messages.error(request, "Sélectionne au moins une carte à exporter.")
        return redirect("anki_review:import_export_fichier")

    notes = Note.objects.filter(id__in=ids_notes).select_related("deck")
    if not request.user.is_staff:
        notes = notes.filter(Q(cree_par__isnull=True) | Q(cree_par__is_staff=True) | Q(cree_par=request.user))
    notes = list(notes)
    if not notes:
        messages.error(request, "Aucune des cartes sélectionnées n'est accessible.")
        return redirect("anki_review:import_export_fichier")

    contenu = exporter_notes_apkg(notes, request.user)
    Activite.objects.bulk_create(
        [Activite(etudiant=request.user, type=Activite.Type.EXPORT) for _ in notes]
    )
    reponse = HttpResponse(contenu, content_type="application/octet-stream")
    reponse["Content-Disposition"] = 'attachment; filename="export.apkg"'
    return reponse


@login_required
def partage_etudiants(request):
    """
    Page de partage entre étudiants, groupée par PAQUET (plutôt que carte
    par carte) pour permettre de tout partager / tout ajouter en une fois :
    - mes_paquets : mes propres paquets contenant des cartes personnelles,
      avec un bouton "tout partager"/"tout retirer"
    - groupes_partages : les cartes partagées par les autres, regroupées par
      (paquet source, partageur) — un même bouton "tout ajouter" pour
      chaque groupe, avec le voyant global du groupe ; matieres_partagees
      range ces groupes par matière, partie, paquet (comme mes_matieres).
    """
    mes_notes = Note.objects.filter(cree_par=request.user).select_related("deck").order_by("-modifie_le")

    mes_paquets = {}
    for note in mes_notes:
        if note.deck_id is None:
            continue
        groupe = mes_paquets.setdefault(note.deck_id, {"deck": note.deck, "notes": [], "toutes_partagees": True})
        groupe["notes"].append(note)
        if not note.partagee_avec_classe:
            groupe["toutes_partagees"] = False
    mes_paquets = sorted(mes_paquets.values(), key=lambda g: g["deck"].nom)

    mes_matieres = _grouper_matieres(mes_paquets)

    notes_partagees = (
        Note.objects.filter(partagee_avec_classe=True)
        .exclude(cree_par=request.user)
        .select_related("deck", "cree_par")
        .order_by("-modifie_le")
    )
    # Une carte est reconnue par son identifiant (guid), pas par la ligne en base : deux élèves qui
    # ont chacun leur copie de la même carte (ex. un .apkg échangé) la partagent sous deux notes.
    # On n'en montre qu'UNE (la plus ancienne), et une carte dont l'identifiant est déjà dans ma
    # révision est « déjà là », quelle que soit la version que je possède.
    mes_guids = guids_de_ma_revision(request.user)
    guids_retirables = _guids_recuperes(request.user)
    notes_partagees = list(notes_partagees)
    plus_ancienne = {}
    for note in notes_partagees:
        if note.guid not in plus_ancienne or note.id < plus_ancienne[note.guid]:
            plus_ancienne[note.guid] = note.id

    groupes_partages = {}
    for note in notes_partagees:
        if note.deck_id is None or plus_ancienne[note.guid] != note.id:
            continue
        statut = "deja" if note.guid in mes_guids else "absente"
        cle = (note.deck_id, note.cree_par_id)
        groupe = groupes_partages.setdefault(cle, {"deck": note.deck, "cree_par": note.cree_par, "notes": []})
        groupe["notes"].append({"note": note, "statut": statut, "retirable": note.guid in guids_retirables})

    groupes_partages = sorted(
        groupes_partages.values(),
        key=lambda g: (_cle_tri_texte(g["deck"].nom), _cle_tri_texte(str(g["cree_par"] or ""))),
    )
    for groupe in groupes_partages:
        groupe["nb_cartes"] = len(groupe["notes"])
        groupe["nb_cartes_deja"] = sum(1 for item in groupe["notes"] if item["statut"] == "deja")
        groupe["nb_retirables"] = sum(1 for item in groupe["notes"] if item["retirable"])
        groupe["tout_deja"] = groupe["nb_cartes_deja"] == groupe["nb_cartes"]
        groupe["etat"] = _etat_recuperation(groupe["nb_cartes"], groupe["nb_cartes_deja"])

    # Même rangement que « mes paquets » : matière, puis partie, puis paquet (un groupe par
    # paquet source et par partageur). Les paquets sans matière vont dans « Sans matière ».
    # Chaque matière et chaque partie porte son état de récupération (tout / une partie / rien).
    matieres_partagees = _grouper_matieres(groupes_partages, sommes=("nb_cartes", "nb_cartes_deja", "nb_retirables"))
    for matiere in matieres_partagees:
        for niveau in [matiere, *matiere["parties"]]:
            niveau["etat"] = _etat_recuperation(niveau["nb_cartes"], niveau["nb_cartes_deja"])

    return render(request, "anki_review/partage_etudiants.html", {
        "mes_matieres": mes_matieres,
        "groupes_partages": groupes_partages,
        "matieres_partagees": matieres_partagees,
    })


def _guids_recuperes(user):
    """Identifiants des cartes que `user` a dans sa révision SANS en être l'auteur (récupérées chez
    un autre élève) : ce sont les seules qu'on peut « retirer » depuis la page de partage — jamais
    une carte qu'il a lui-même écrite, même si une copie de même identifiant est partagée."""
    return {
        str(g) for g in Card.objects.filter(etudiant=user)
        .exclude(note__cree_par=user).values_list("note__guid", flat=True)
    }


def _retirer_cartes_recuperees(user, guids):
    """Retire de la révision de `user` ses cartes récupérées dont l'identifiant est dans `guids`
    (sa progression sur ces cartes est perdue ; la note, elle, reste intacte pour les autres).
    Renvoie le nombre de cartes retirées."""
    cartes = list(
        Card.objects.filter(etudiant=user, note__guid__in=list(guids))
        .exclude(note__cree_par=user).select_related("note")
    )
    for carte in cartes:
        _retirer_de_ma_revision(carte, user)
    return len(cartes)


def _etat_recuperation(nb_cartes, nb_deja):
    """État d'un ensemble de cartes partagées vu par l'élève : « identique » (toutes déjà dans sa
    révision), « absente » (aucune) ou « differente » (une partie seulement) — ce sont les noms
    des voyants de couleur (vert, gris, ambre)."""
    if nb_cartes and nb_deja >= nb_cartes:
        return "identique"
    return "differente" if nb_deja else "absente"


def guids_de_ma_revision(user):
    """Identifiants (guid) des cartes que `user` a déjà dans sa révision, qu'elles viennent de
    ses propres notes ou de notes partagées : sert à ne jamais créer une seconde carte du même
    identifiant, même si c'est une autre version (autre note) de la même carte."""
    return {str(g) for g in Card.objects.filter(etudiant=user).values_list("note__guid", flat=True)}


def _est_ajax(request):
    """Requête envoyée par fetch() depuis la page (en-tête posé par notre JS) :
    on répond en JSON au lieu de rediriger, pour ne pas recharger la page."""
    return request.headers.get("X-Requested-With") == "XMLHttpRequest"


@login_required
def partager_paquet_toggle(request, deck_id):
    """Partage ou retire du partage TOUTES mes notes d'un paquet donné en
    une fois, plutôt que carte par carte."""
    if request.method == "POST":
        mes_notes = Note.objects.filter(deck_id=deck_id, cree_par=request.user)
        tout_deja_partage = not mes_notes.filter(partagee_avec_classe=False).exists()
        partage = not tout_deja_partage
        mes_notes.update(
            partagee_avec_classe=partage,
            partagee_le=timezone.now() if partage else None,
        )
        if _est_ajax(request):
            return JsonResponse({"partagee": not tout_deja_partage})
    return redirect("anki_review:partage_etudiants")


def _retirer_de_ma_revision(carte, utilisateur):
    """Retire UNE carte de la révision de `utilisateur`, sans priver personne d'une carte
    qu'il utilise : si `utilisateur` en était propriétaire, la propriété passe au plus
    ancien détenteur restant ; la note n'est supprimée que si plus personne ne l'a.
    Renvoie True si la note a été supprimée."""
    note = carte.note
    etait_proprietaire = note.cree_par_id == utilisateur.id
    carte.delete()
    if not etait_proprietaire:
        return False
    carte_suivante = Card.objects.filter(note=note).order_by("cree_le", "id").first()
    if carte_suivante:
        # Le nouveau propriétaire devient l'auteur : le paquet de la note est alors le sien.
        note.cree_par = carte_suivante.etudiant
        note.deck = carte_suivante.deck
        note.save(update_fields=["cree_par", "deck"])
        return False
    miroir_id = note.note_miroir_id
    note.delete()
    if miroir_id:
        Note.objects.filter(pk=miroir_id).delete()
    return True


@login_required
def supprimer_mes_cartes_paquet(request, deck_id):
    """Retire en bloc toutes MES cartes de ce paquet (celles que j'ai dans
    ma révision, que j'en sois propriétaire ou non) — même logique que
    supprimer_note, répétée pour chacune : pour celles dont j'étais
    propriétaire, la propriété passe au détenteur restant le plus ancien
    (ou la note est supprimée si plus personne ne l'a) ; pour les autres,
    ça ne retire que ma Card, sans toucher à la note."""
    if request.method == "POST":
        mes_cartes = list(Card.objects.filter(deck_id=deck_id, etudiant=request.user).select_related("note"))
        nb = len(mes_cartes)
        for carte in mes_cartes:
            _retirer_de_ma_revision(carte, request.user)
        messages.success(request, f"{nb} carte{'s' if nb > 1 else ''} retirée{'s' if nb > 1 else ''} de ta révision.")
    return redirect("anki_review:partage_etudiants")


@login_required
def partager_note_toggle(request, note_id):
    """Bascule le statut partagé/privé d'une note — action explicite et
    réversible, jamais automatique."""
    note = get_object_or_404(Note, id=note_id)
    if not _peut_editer_directement(request.user, note):
        return HttpResponseForbidden("Tu ne peux partager que tes propres cartes.")
    if request.method == "POST":
        note.partagee_avec_classe = not note.partagee_avec_classe
        note.partagee_le = timezone.now() if note.partagee_avec_classe else None
        note.save(update_fields=["partagee_avec_classe", "partagee_le"])
        if _est_ajax(request):
            return JsonResponse({"partagee": note.partagee_avec_classe})
    return redirect("anki_review:partage_etudiants")


def _lien_changer(notes):
    return reverse("anki_review:ranger_cartes") + "?notes=" + ",".join(str(n.id) for n in notes)


def _recuperer(request, notes):
    """Récupère `notes` dans la révision de l'utilisateur, sans rien lui demander : dans le
    paquet que sa règle de rangement désigne, sinon dans un paquet à lui de même nom que
    l'original (créé si besoin). S'il n'est pas d'accord, le lien « Changer » rouvre l'écran de
    choix. Renvoie (destination, creees)."""
    par_destination = {}
    for note in notes:
        destination = gestion_paquets.paquet_par_defaut(request.user, note)
        par_destination.setdefault(destination.id, (destination, []))[1].append(note)
    creees = []
    for destination, lot in par_destination.values():
        nouvelles, _ = gestion_paquets.ranger(request.user, lot, destination)
        creees += nouvelles
    for carte in creees:
        Activite.journaliser(request.user, Activite.Type.RECUPERATION, carte)
    premiere = next(iter(par_destination.values()))[0]
    return premiere, creees


@login_required
def ajouter_carte_partagee(request, note_id):
    """
    "Ajouter" une carte partagée : ça ne fait que créer une Card pour soi sur la note EXISTANTE
    (pas de copie). Elle est rangée aussitôt dans un paquet À SOI : celui que la règle de
    rangement désigne, sinon un paquet de même nom que l'original (« Changer » pour choisir autrement).
    """
    if request.method != "POST":
        return redirect("anki_review:partage_etudiants")
    if request.user.is_staff:
        return HttpResponseForbidden("Réservé aux étudiants — le prof ne récupère pas de cartes ici.")

    note = get_object_or_404(Note, id=note_id, partagee_avec_classe=True)
    if Card.objects.filter(etudiant=request.user, note__guid=note.guid).exists():
        if _est_ajax(request):
            return JsonResponse({"cree": False})
        messages.success(request, "Tu avais déjà cette carte.")
        return redirect("anki_review:partage_etudiants")

    destination, creees = _recuperer(request, [note])
    if _est_ajax(request):
        return JsonResponse({"cree": True, "deck": destination.nom, "changer": _lien_changer([note])})
    messages.success(request, format_html(
        "Carte rangée dans « {} ». <a href=\"{}\">Changer</a>", destination.nom, _lien_changer([note])))
    return redirect("anki_review:partage_etudiants")


@login_required
def ajouter_paquet_partage(request, deck_id, cree_par_id):
    """Ajoute EN BLOC toutes les cartes qu'un même étudiant a partagées
    depuis un paquet donné — une Card par note, sans rien dupliquer, rangées dans un paquet à
    soi (règle de rangement, sinon un paquet de même nom que l'original)."""
    if request.method != "POST":
        return redirect("anki_review:partage_etudiants")
    if request.user.is_staff:
        return HttpResponseForbidden("Réservé aux étudiants — le prof ne récupère pas de cartes ici.")
    deck_source = get_object_or_404(Deck, id=deck_id)
    deja = Card.objects.filter(etudiant=request.user).values("note_id")
    notes = list(
        Note.objects.filter(deck_id=deck_id, cree_par_id=cree_par_id, partagee_avec_classe=True)
        .exclude(id__in=deja).exclude(guid__in=list(guids_de_ma_revision(request.user))).order_by("id")
    )
    if not notes:
        if _est_ajax(request):
            return JsonResponse({"nouvelles": 0})
        messages.success(request, "Tu avais déjà toutes ces cartes.")
        return redirect("anki_review:partage_etudiants")

    destination, creees = _recuperer(request, notes)
    nb = len(creees)
    if _est_ajax(request):
        return JsonResponse({"nouvelles": nb, "deck": destination.nom, "changer": _lien_changer(notes)})
    messages.success(request, format_html(
        "Paquet « {} » ajouté : {} nouvelle{} carte{}, rangée{} dans « {} ». <a href=\"{}\">Changer</a>",
        deck_source.nom, nb, "s" if nb > 1 else "", "s" if nb > 1 else "", "s" if nb > 1 else "",
        destination.nom, _lien_changer(notes)))
    return redirect("anki_review:partage_etudiants")


@login_required
def retirer_carte_partagee(request, note_id):
    """« Retirer » une carte récupérée chez un autre élève : ne retire que MA carte (ma progression),
    jamais la note ni une carte que j'ai écrite. Réservé aux étudiants, comme « Ajouter »."""
    if request.method != "POST":
        return redirect("anki_review:partage_etudiants")
    if request.user.is_staff:
        return HttpResponseForbidden("Réservé aux étudiants — le prof ne récupère pas de cartes ici.")
    note = get_object_or_404(Note, id=note_id, partagee_avec_classe=True)
    nb = _retirer_cartes_recuperees(request.user, [note.guid])
    if _est_ajax(request):
        return JsonResponse({"retirees": nb})
    messages.success(request, "Carte retirée de ta révision." if nb else "Cette carte n'était pas dans ta révision.")
    return redirect("anki_review:partage_etudiants")


@login_required
def retirer_paquet_partage(request, deck_id, cree_par_id):
    """« Tout retirer » : retire de ma révision toutes les cartes que j'ai récupérées depuis ce
    groupe (paquet source + partageur) — l'inverse de ajouter_paquet_partage."""
    if request.method != "POST":
        return redirect("anki_review:partage_etudiants")
    if request.user.is_staff:
        return HttpResponseForbidden("Réservé aux étudiants — le prof ne récupère pas de cartes ici.")
    guids = Note.objects.filter(
        deck_id=deck_id, cree_par_id=cree_par_id, partagee_avec_classe=True,
    ).values_list("guid", flat=True)
    nb = _retirer_cartes_recuperees(request.user, guids)
    if _est_ajax(request):
        return JsonResponse({"retirees": nb})
    messages.success(request, f"{nb} carte{'s' if nb > 1 else ''} retirée{'s' if nb > 1 else ''} de ta révision.")
    return redirect("anki_review:partage_etudiants")


def _notes_a_ranger(utilisateur, ids):
    """Les notes demandées sur l'écran « ranger » : celles que j'ai déjà (à déplacer) ou que la
    classe partage (à récupérer) — rien d'autre."""
    return list(
        Note.objects.filter(id__in=ids)
        .filter(Q(cards__etudiant=utilisateur) | Q(partagee_avec_classe=True))
        .select_related("deck").distinct().order_by("id")
    )


@login_required
def ranger_cartes(request):
    """Choisir dans quel paquet à soi ranger des cartes qu'on récupère (ou qu'on a déjà : « Changer »).
    Proposition par défaut : un paquet de même nom que l'original (créé si besoin) ; ou un de mes
    paquets existants. Case « se souvenir » : les prochaines cartes venant du même paquet seront
    rangées là sans rien demander (règle modifiable dans « Rangement automatique »)."""
    if request.user.is_staff:
        return HttpResponseForbidden("Réservé aux étudiants — le prof ne récupère pas de cartes ici.")
    source = request.POST if request.method == "POST" else request.GET
    ids = [int(i) for i in (source.get("notes") or "").split(",") if i.strip().isdigit()]
    notes = _notes_a_ranger(request.user, ids)
    if not notes:
        messages.error(request, "Aucune carte à ranger.")
        return redirect("anki_review:partage_etudiants")

    origines = {n.deck_id: n.deck for n in notes if n.deck_id and n.deck.cree_par_id != request.user.id}
    origine = next(iter(origines.values())) if len(origines) == 1 else None
    mes_decks = gestion_paquets.mes_paquets(request.user)
    meme_nom = gestion_paquets.paquet_de_meme_nom(request.user, origine, creer=False) if origine else None

    if request.method == "POST":
        choix = request.POST.get("choix")
        destination = None
        if choix == "meme_nom" and origine:
            destination = meme_nom or gestion_paquets.paquet_de_meme_nom(request.user, origine)
        elif choix == "nouveau":
            nom = (request.POST.get("nouveau_nom") or "").strip()[:200]
            if nom:
                destination = gestion_paquets.creer_paquet(
                    request.user, nom, matiere=origine.matiere if origine else "",
                    partie=origine.partie if origine else "")
        elif choix == "existant":
            destination = mes_decks.filter(pk=request.POST.get("deck_existant") or 0).first()
        if destination is None:
            messages.error(request, "Choisis le paquet où ranger ces cartes.")
            return redirect(_lien_changer(notes))
        creees, deplacees = gestion_paquets.ranger(
            request.user, notes, destination, souvenir=bool(request.POST.get("souvenir")))
        for carte in creees:
            Activite.journaliser(request.user, Activite.Type.RECUPERATION, carte)
        nb = len(creees) + deplacees
        texte = f"{nb} carte{'s' if nb > 1 else ''} rangée{'s' if nb > 1 else ''} dans « {destination.nom} »."
        if request.POST.get("souvenir") and origines:
            texte += " Les prochaines cartes de ce paquet iront aussi là."
        messages.success(request, texte)
        return redirect("anki_review:partage_etudiants")

    deja = set(Card.objects.filter(etudiant=request.user, note__in=notes).values_list("note_id", flat=True))
    return render(request, "anki_review/ranger_cartes.html", {
        "notes": notes, "ids": ",".join(str(n.id) for n in notes),
        "nb_nouvelles": len([n for n in notes if n.id not in deja]), "nb_deja": len(deja),
        "origine": origine, "meme_nom": meme_nom, "decks": _decks_pour_selecteur(mes_decks),
        "peut_souvenir": bool(origines),
    })


@login_required
def deplacer_cartes(request, deck_id):
    """Déplace d'un coup toutes les cartes d'un de MES paquets vers un autre de mes paquets."""
    source = get_object_or_404(gestion_paquets.mes_paquets(request.user), pk=deck_id)
    nb = Card.objects.filter(deck=source, etudiant=request.user).count()
    if not nb:
        messages.info(request, "Ce paquet ne contient aucune carte : rien à déplacer.")
        return redirect("anki_review:edition")

    destinations = gestion_paquets.mes_paquets(request.user).exclude(pk=source.pk)
    if request.method == "POST":
        destination = destinations.filter(pk=request.POST.get("destination") or 0).first()
        if destination is None:
            messages.error(request, "Choisis le paquet de destination.")
            return redirect("anki_review:deplacer_cartes", deck_id=source.id)
        try:
            nb = gestion_paquets.deplacer_mes_cartes(request.user, source, destination)
        except gestion_paquets.DeplacementImpossible as e:
            messages.error(request, str(e))
            return redirect("anki_review:edition")
        messages.success(
            request, f"{nb} carte{'s' if nb > 1 else ''} déplacée{'s' if nb > 1 else ''} vers « {destination.nom} ».")
        return redirect("anki_review:edition")

    return render(request, "anki_review/deplacer_cartes.html", {
        "deck": source, "nb": nb, "decks": _decks_pour_selecteur(destinations),
    })


@login_required
def voir_proposition(request, proposition_id):
    """Écran de validation d'une proposition de modification : montre les
    deux versions (actuelle / proposée) côte à côte, pour que le
    propriétaire (ou le prof) accepte ou refuse en connaissance de cause."""
    proposition = get_object_or_404(
        PropositionModification.objects.select_related("note", "note__cree_par", "auteur"),
        id=proposition_id,
    )
    if not (request.user.is_staff or proposition.note.cree_par_id == request.user.id):
        return HttpResponseForbidden("Seul le propriétaire de la carte (ou le prof) peut traiter cette proposition.")
    return render(request, "anki_review/voir_proposition.html", {"proposition": proposition})


@login_required
def accepter_proposition(request, proposition_id):
    """Applique le contenu proposé à la note elle-même — visible aussitôt
    par tout le monde qui l'a dans sa révision."""
    proposition = get_object_or_404(PropositionModification.objects.select_related("note"), id=proposition_id)
    if not (request.user.is_staff or proposition.note.cree_par_id == request.user.id):
        return HttpResponseForbidden("Seul le propriétaire de la carte (ou le prof) peut traiter cette proposition.")
    if proposition.statut != PropositionModification.Statut.EN_ATTENTE:
        messages.info(request, "Cette proposition a déjà été traitée.")
        return redirect("anki_review:edition")
    if request.method == "POST":
        note = proposition.note
        note.question = proposition.question
        note.reponse = proposition.reponse
        note.tags = proposition.tags
        note.save()
        proposition.statut = PropositionModification.Statut.ACCEPTEE
        proposition.traitee_le = timezone.now()
        proposition.save(update_fields=["statut", "traitee_le"])
        messages.success(request, "Proposition acceptée — la carte est mise à jour pour tout le monde.")
    return redirect("anki_review:edition")


@login_required
def refuser_proposition(request, proposition_id):
    proposition = get_object_or_404(PropositionModification.objects.select_related("note"), id=proposition_id)
    if not (request.user.is_staff or proposition.note.cree_par_id == request.user.id):
        return HttpResponseForbidden("Seul le propriétaire de la carte (ou le prof) peut traiter cette proposition.")
    if proposition.statut != PropositionModification.Statut.EN_ATTENTE:
        messages.info(request, "Cette proposition a déjà été traitée.")
        return redirect("anki_review:edition")
    if request.method == "POST":
        proposition.statut = PropositionModification.Statut.REFUSEE
        proposition.traitee_le = timezone.now()
        proposition.save(update_fields=["statut", "traitee_le"])
        messages.success(request, "Proposition refusée.")
    return redirect("anki_review:edition")


# Périodes proposées sur la page Trafic (en jours) — la première est celle
# affichée par défaut.
PERIODES_TRAFIC = [30, 7, 90]


@login_required
def trafic(request):
    """
    Page réservée aux profs : pour chaque jour de la période, le nombre de
    révisions (chaque réponse compte, cf. Activite), d'ajouts (éditeur), de
    récupérations, d'imports et d'exports de cartes, avec le détail par étudiant dans une liste
    déroulante. Seuls apparaissent les jours et les étudiants ayant eu au
    moins une activité ; l'activité des profs (is_staff) n'est pas comptée.
    Les jours sont découpés à l'heure de Paris (TruncDate suit TIME_ZONE).
    """
    if not request.user.is_staff:
        return HttpResponseForbidden("Page réservée aux professeurs.")

    try:
        periode = int(request.GET.get("jours", PERIODES_TRAFIC[0]))
    except ValueError:
        periode = PERIODES_TRAFIC[0]
    if periode not in PERIODES_TRAFIC:
        periode = PERIODES_TRAFIC[0]

    # Minuit (heure locale) du premier jour de la période, aujourd'hui inclus.
    aujourd_hui = timezone.localdate()
    debut = timezone.make_aware(
        datetime.combine(aujourd_hui - timedelta(days=periode - 1), time.min)
    )

    lignes = (
        Activite.objects.filter(date__gte=debut, etudiant__is_staff=False)
        .annotate(jour=TruncDate("date"))
        .values("jour", "etudiant_id", "type")
        .annotate(nb=Count("id"))
    )

    # jour -> {"totaux": {type: nb}, "etudiants": {etudiant_id: {type: nb}}}
    types = [t.value for t in Activite.Type]
    jours = {}
    for ligne in lignes:
        jour = jours.setdefault(ligne["jour"], {"totaux": dict.fromkeys(types, 0), "etudiants": {}})
        jour["totaux"][ligne["type"]] += ligne["nb"]
        compteurs = jour["etudiants"].setdefault(ligne["etudiant_id"], dict.fromkeys(types, 0))
        compteurs[ligne["type"]] += ligne["nb"]

    # Une seule requête pour les noms (et classes) de tous les étudiants concernés.
    ids = {eid for jour in jours.values() for eid in jour["etudiants"]}
    etudiants = {
        u.id: u for u in get_user_model().objects.filter(id__in=ids).select_related("classe")
    }

    jours_affiches = []
    for date_jour in sorted(jours, reverse=True):
        jour = jours[date_jour]
        detail = [
            {"etudiant": etudiants[eid], **compteurs}
            for eid, compteurs in jour["etudiants"].items()
            if eid in etudiants
        ]
        # Tri par classe puis par nom, pour retrouver facilement un élève.
        detail.sort(key=lambda d: (
            d["etudiant"].classe.name if d["etudiant"].classe else "",
            str(d["etudiant"]).lower(),
        ))
        jours_affiches.append({"date": date_jour, "totaux": jour["totaux"], "detail": detail})

    return render(request, "anki_review/trafic.html", {
        "jours": jours_affiches,
        "periode": periode,
        "periodes": sorted(PERIODES_TRAFIC),
        "aujourd_hui": aujourd_hui,
    })
