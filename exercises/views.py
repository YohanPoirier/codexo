import itertools
import json
import math
from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Sum, Count, Min
from django.db.models.functions import TruncDate
from django.http import Http404, HttpResponseBadRequest, JsonResponse, HttpResponseNotAllowed
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_protect

from accounts.models import User, Classe
from .models import Theme, Exercise, Result, Abandonment, Hint, HintReveal, DemandeAide, StepperUsage, LectureRappels
from .rappels import a_des_rappels, rappels_html

# Durée pendant laquelle un exercice est verrouillé après un abandon (voir abandon_exercise
# ci-dessous). Passé ce délai, l'étudiant peut retenter l'exercice normalement.
ABANDON_LOCK_DURATION = timedelta(minutes=30)

# En local (DEBUG=True), le verrou est désactivé pour ne pas gêner les tests/débogage :
# un abandon est toujours enregistré en base, mais il ne bloque jamais l'accès à l'exercice.
# En production (DEBUG=False), le verrou reste actif normalement pour les étudiants.
ABANDON_LOCK_ENABLED = not settings.DEBUG

# Temps maximum (en secondes) qu'un seul envoi de submit_result peut ajouter à
# Result.time_seconds. Filet de sécurité côté serveur : le calcul du temps passé
# se fait côté navigateur (voir exercise.js), qui resynchronise normalement son
# chrono quand l'onglet revient au premier plan après une pause — mais un cas
# limite qui lui échapperait (mise en veille système, navigateur ne déclenchant
# pas l'événement de façon fiable...) pourrait sinon faire remonter des durées
# aberrantes (ex: un exercice "fini" en 15h) qui fausseraient les stats et la
# page Trafic. 1h par envoi est largement suffisant pour un exercice normal.
TEMPS_MAX_PAR_ENVOI_SECONDES = 3600


def pas_a_pas_autorise(user):
    """Le mode pas à pas est réservé aux superusers, sauf une fois ouvert aux élèves
    (réglage PAS_A_PAS_ELEVES, voir settings.py)."""
    return user.is_authenticated and (user.is_superuser or settings.PAS_A_PAS_ELEVES)


def superuser_required(view_func):
    """Comme @staff_member_required (utilisé pour les autres pages de l'"Espace
    prof" : stats, visibilité, demandes d'aide...), mais réservé aux superusers.
    Utilisé uniquement pour la page "journal" ci-dessous, qui affiche le contenu
    brut du fichier de log serveur (chemins, tracebacks) : plus sensible que le
    reste de l'espace prof, donc pas ouvert à tout compte is_staff."""
    return user_passes_test(lambda u: u.is_active and u.is_superuser)(view_func)


@login_required
def theme_list(request):
    themes = Theme.objects.all().prefetch_related("enabled_for_classes")
    data = []
    for theme in themes:
        if not theme.is_visible_for(request.user):
            continue
        # Ne compter que les exercices réellement visibles pour la classe de l'élève :
        # sinon le total affiché ici (ex: "2 / 8") ne correspond pas à ce qu'il voit
        # vraiment en ouvrant le thème (exercise_list, qui filtre déjà avec is_visible_for).
        visible_exercise_ids = [
            ex.id for ex in theme.exercises.all().prefetch_related("enabled_for_classes")
            if ex.is_visible_for(request.user)
        ]
        total = len(visible_exercise_ids)
        done = (
            Result.objects.filter(user=request.user, exercise_id__in=visible_exercise_ids, success=True)
            .values("exercise_id")
            .distinct()
            .count()
        )
        data.append({"theme": theme, "total": total, "done": done})
    contexte = {"themes_data": data}
    if settings.NOTIFICATIONS_CODEXO:  # bandeau d'invitation aux notifications (désactivé pour l'instant)
        from anki_review.views_notifications import contexte_invitation

        contexte.update(contexte_invitation(request.user))
    return render(request, "exercises/theme_list.html", contexte)


@login_required
def exercise_list(request, theme_slug):
    theme = get_object_or_404(Theme, slug=theme_slug)
    if not theme.is_visible_for(request.user):
        messages.info(request, f"« {theme.name} » n'est pas disponible pour ta classe.")
        return redirect("theme_list")

    solved_ids = set(
        Result.objects.filter(user=request.user, exercise__theme=theme, success=True)
        .values_list("exercise_id", flat=True)
    )

    # Pour chaque exercice de ce thème, on ne garde que la date du DERNIER abandon (le plus
    # récent) : c'est lui qui détermine si l'exercice est encore verrouillé ou non.
    latest_abandon_at = {}
    for ab in Abandonment.objects.filter(user=request.user, exercise__theme=theme):
        current = latest_abandon_at.get(ab.exercise_id)
        if current is None or ab.created_at > current:
            latest_abandon_at[ab.exercise_id] = ab.created_at
    now = timezone.now()
    locked_retry_at = {
        ex_id: ts + ABANDON_LOCK_DURATION
        for ex_id, ts in latest_abandon_at.items()
        if ABANDON_LOCK_ENABLED and now < ts + ABANDON_LOCK_DURATION
    }
    locked_ids = set(locked_retry_at.keys())

    # On exclut les exercices non visibles pour la classe de l'étudiant (le thème lui-même
    # vient d'être vérifié ci-dessus via is_visible_for, qui teste aussi le thème ; ici on
    # revérifie par exercice pour prendre en compte enabled_for_classes propre à l'exercice).
    exercises = [
        ex for ex in theme.exercises.all().prefetch_related("enabled_for_classes")
        if ex.is_visible_for(request.user)
    ]
    return render(
        request,
        "exercises/exercise_list.html",
        {
            "theme": theme,
            "exercises": exercises,
            "solved_ids": solved_ids,
            "locked_ids": locked_ids,
            "locked_retry_at": locked_retry_at,
            "schema_summary": theme.schema_summary,
            "a_des_rappels": a_des_rappels(theme),
        },
    )


@login_required
def rappels(request, theme_slug):
    """Rappels de cours d'un thème (Theme.rappels, en Markdown) : une page unique, ouverte
    depuis la ligne « Rappels » en haut de la liste des exercices. Même règle de visibilité
    que le thème ; un thème sans rappels renvoie vers sa liste d'exercices."""
    theme = get_object_or_404(Theme, slug=theme_slug)
    if not theme.is_visible_for(request.user):
        messages.info(request, f"« {theme.name} » n'est pas disponible pour ta classe.")
        return redirect("theme_list")
    if not a_des_rappels(theme):
        return redirect("exercise_list", theme_slug=theme.slug)
    html = rappels_html(theme)
    return render(
        request,
        "exercises/rappels.html",
        {
            "theme": theme,
            "rappels_html": html,
            # Éditeur + moteur Python chargés seulement si la page contient du code exécutable.
            "a_blocs_exec": 'class="rappel-exec"' in html,
            # Coloration syntaxique (CodeMirror en lecture seule) des blocs ```python et ```sql
            # non exécutables : chargée seulement si la page contient un bloc de code balisé.
            "a_code_colore": 'class="language-' in html,
        },
    )


@login_required
def rappels_lecture(request, theme_slug):
    """Enregistre la part du cours vue à l'écran (progression entre 0 et 1), envoyée par
    navigator.sendBeacon depuis static/js/rappels-lecture.js quand on quitte la page des
    rappels. Une ligne par (étudiant, thème, jour), qui garde le maximum de la journée ;
    comptée sur la page Trafic."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    theme = get_object_or_404(Theme, slug=theme_slug)
    if not theme.is_visible_for(request.user):
        return JsonResponse({"error": "thème indisponible"}, status=403)
    try:
        progression = float(request.POST.get("progression", ""))
    except ValueError:
        return JsonResponse({"error": "progression invalide"}, status=400)
    if not math.isfinite(progression):
        return JsonResponse({"error": "progression invalide"}, status=400)
    progression = min(max(progression, 0.0), 1.0)
    if progression > 0:
        ligne, cree = LectureRappels.objects.get_or_create(
            user=request.user, theme=theme, jour=timezone.localdate(),
            defaults={"progression": progression},
        )
        if not cree and progression > ligne.progression:
            ligne.progression = progression
            ligne.save(update_fields=["progression"])
    return JsonResponse({"ok": True})


def exercice_suivant(user, theme, exercise):
    """Prochain exercice du thème (dans l'ordre de la liste) APRÈS `exercise`, que l'étudiant
    n'a pas encore réussi, visible pour sa classe et non verrouillé par un abandon récent.
    Renvoie None s'il n'y en a pas (l'étudiant est alors renvoyé vers la liste du thème)."""
    solved_ids = set(
        Result.objects.filter(user=user, exercise__theme=theme, success=True)
        .values_list("exercise_id", flat=True)
    )
    latest_abandon_at = {}
    for ab in Abandonment.objects.filter(user=user, exercise__theme=theme):
        current = latest_abandon_at.get(ab.exercise_id)
        if current is None or ab.created_at > current:
            latest_abandon_at[ab.exercise_id] = ab.created_at
    now = timezone.now()

    vu_courant = False
    for ex in theme.exercises.all().prefetch_related("enabled_for_classes"):
        if ex.id == exercise.id:
            vu_courant = True
            continue
        if not vu_courant:
            continue
        if ex.id in solved_ids or not ex.is_visible_for(user):
            continue
        ts = latest_abandon_at.get(ex.id)
        if ABANDON_LOCK_ENABLED and ts is not None and now < ts + ABANDON_LOCK_DURATION:
            continue
        return ex
    return None


@login_required
def exercise_detail(request, theme_slug, exercise_slug):
    theme = get_object_or_404(Theme, slug=theme_slug)
    exercise = get_object_or_404(Exercise, theme=theme, slug=exercise_slug)

    # Re-vérifié ici (pas seulement dans exercise_list) : un étudiant pourrait accéder
    # directement à l'URL de l'exercice, en contournant le filtrage de la liste.
    if not exercise.is_visible_for(request.user):
        messages.info(request, f"« {exercise.title} » n'est pas disponible pour ta classe.")
        return redirect("exercise_list", theme_slug=theme.slug)

    last_abandonment = (
        Abandonment.objects.filter(user=request.user, exercise=exercise).order_by("-created_at").first()
    )
    retry_at = last_abandonment.created_at + ABANDON_LOCK_DURATION if last_abandonment else None
    locked = ABANDON_LOCK_ENABLED and retry_at is not None and timezone.now() < retry_at

    # Juste après avoir confirmé un abandon (voir abandon_exercise), ce drapeau de session est
    # posé puis consommé ici via .pop() : la solution s'affiche donc UNE SEULE FOIS, à l'instant
    # précis où l'étudiant vient de confirmer — que le verrou soit actif ou non (DEBUG).
    just_abandoned = request.session.pop("just_abandoned_exercise_id", None) == exercise.id

    if locked and not just_abandoned:
        messages.info(
            request,
            f"« {exercise.title} » est indisponible jusqu'au {retry_at:%d/%m/%Y à %H:%M} "
            f"(abandon récent). Reviens à ce moment-là pour le retenter.",
        )
        return redirect("exercise_list", theme_slug=theme.slug)

    last_result = (
        Result.objects.filter(user=request.user, exercise=exercise).order_by("-created_at").first()
    )
    hints = list(exercise.hints.all())
    pending_demande_aide = DemandeAide.objects.filter(
        eleve=request.user, exercise=exercise, traite=False
    ).exists()
    return render(
        request,
        "exercises/exercise_detail.html",
        {
            "theme": theme,
            "exercise": exercise,
            "last_result": last_result,
            "hints": hints,
            "show_solution_once": just_abandoned,
            "retry_at": retry_at,
            "pending_demande_aide": pending_demande_aide,
            "next_exercise": exercice_suivant(request.user, theme, exercise),
            "pas_a_pas": pas_a_pas_autorise(request.user) and exercise.kind != Exercise.SQL,
            "schema_summary": exercise.schema_summary,
        },
    )


@login_required
def exercise_stepper(request, theme_slug, exercise_slug):
    """Page du mode pas à pas : le code d'un exercice Python exécuté ligne par ligne, sur une
    page épurée (voir static/js/stepper.js). Réservée aux superusers tant que le pas à pas
    n'est pas ouvert aux élèves (voir pas_a_pas_autorise).

    Le code de départ de la page est le dernier code enregistré pour cet exercice (ou le code
    de départ de l'exercice) : exercise.js transmet en plus, via le navigateur, le code actuel
    de l'éditeur quand on arrive depuis la page de l'exercice."""
    theme = get_object_or_404(Theme, slug=theme_slug)
    exercise = get_object_or_404(Exercise, theme=theme, slug=exercise_slug, kind=Exercise.PYTHON)
    if not pas_a_pas_autorise(request.user):
        return redirect("exercise_detail", theme_slug=theme.slug, exercise_slug=exercise.slug)
    # Mêmes règles que la page de l'exercice : exercice visible pour la classe, et pas
    # verrouillé après un abandon (sinon le pas à pas permettrait de le contourner).
    if not exercise.is_visible_for(request.user):
        messages.info(request, f"« {exercise.title} » n'est pas disponible pour ta classe.")
        return redirect("exercise_list", theme_slug=theme.slug)
    last_abandonment = (
        Abandonment.objects.filter(user=request.user, exercise=exercise).order_by("-created_at").first()
    )
    if (ABANDON_LOCK_ENABLED and last_abandonment is not None
            and timezone.now() < last_abandonment.created_at + ABANDON_LOCK_DURATION):
        return redirect("exercise_detail", theme_slug=theme.slug, exercise_slug=exercise.slug)
    last_result = (
        Result.objects.filter(user=request.user, exercise=exercise).order_by("-created_at").first()
    )
    if last_result is not None and last_result.submitted_code:
        initial_code = last_result.submitted_code
    else:
        initial_code = exercise.starter_code
    return render(
        request,
        "exercises/exercise_stepper.html",
        {"theme": theme, "exercise": exercise, "initial_code": initial_code},
    )


# Garde-fou : un envoi ne peut pas compter plus d'étapes que ça (la trace est de toute
# façon limitée à 5000 étapes, et on peut aller et venir).
MAX_ETAPES_PAR_ENVOI = 20000


@login_required
def stepper_usage(request, exercise_id):
    """Enregistre le nombre de clics Avancer/Reculer faits sur la page pas à pas (envoyé par
    navigator.sendBeacon depuis static/js/stepper.js). Compté sur la page Trafic."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    exercise = get_object_or_404(Exercise, id=exercise_id)
    try:
        steps = int(request.POST.get("steps", ""))
    except ValueError:
        return JsonResponse({"error": "steps invalide"}, status=400)
    if steps < 1:
        return JsonResponse({"error": "steps invalide"}, status=400)
    StepperUsage.objects.create(user=request.user, exercise=exercise, steps=min(steps, MAX_ETAPES_PAR_ENVOI))
    return JsonResponse({"ok": True})


@login_required
def abandon_exercise(request, exercise_id):
    """Enregistre l'abandon d'un exercice (l'étudiant a confirmé vouloir voir la solution).
    Verrouille l'exercice pendant ABANDON_LOCK_DURATION : il ne sera alors même plus
    consultable (voir exercise_detail), à l'exception de cet instant précis, où la solution
    s'affiche une seule fois (drapeau de session 'just_abandoned_exercise_id').

    Cette ligne Abandonment sert aussi, indépendamment de tout le reste (réussite ou non), de
    trace fiable de "l'étudiant a vu le corrigé" pour la page de stats (voir la vue stats)."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    exercise = get_object_or_404(Exercise, id=exercise_id)
    Abandonment.objects.create(user=request.user, exercise=exercise)
    request.session["just_abandoned_exercise_id"] = exercise.id
    return redirect("exercise_detail", theme_slug=exercise.theme.slug, exercise_slug=exercise.slug)


@login_required
def intro_pas_a_pas(request):
    """Présentation du mode pas à pas, montrée une fois à chaque élève (voir
    exercises/middleware.py). « J'ai compris » (POST) la marque comme vue et renvoie vers la
    page que l'élève demandait au départ."""
    suite = request.POST.get("next") or request.GET.get("next") or ""
    if not url_has_allowed_host_and_scheme(suite, allowed_hosts={request.get_host()},
                                           require_https=request.is_secure()):
        suite = ""
    if request.method == "POST":
        if not request.user.a_vu_intro_pas_a_pas:
            request.user.a_vu_intro_pas_a_pas = True
            request.user.save(update_fields=["a_vu_intro_pas_a_pas"])
        return redirect(suite or "theme_list")
    return render(request, "exercises/intro_pas_a_pas.html", {"next": suite})


@login_required
def guide(request):
    """Page statique expliquant le fonctionnement du site aux étudiants (thèmes/exercices,
    éditeur et bouton Vérifier, pas à pas, indices, abandon vs demande d'aide). Seule partie
    dynamique : la section sur le pas à pas n'apparaît que pour qui y a accès."""
    return render(request, "exercises/guide.html", {"pas_a_pas": pas_a_pas_autorise(request.user)})


@login_required
def sandbox(request):
    """Bac à sable : éditeur Python libre + fenêtre de résultat (print et erreurs
    uniquement), exécuté entièrement dans le navigateur via Pyodide (voir
    static/js/sandbox.js). Aucun contenu dynamique ni enregistrement côté serveur : le code
    est seulement conservé dans le localStorage du navigateur."""
    return render(request, "exercises/sandbox.html")


@login_required
def exercise_tests(request, exercise_id):
    """Renvoie le code de test associé à un exercice pour exécution côté navigateur (Pyodide).

    Renvoie aussi 'solution_code' (Python) ou la requête correcte (SQL) : le corrigé est
    affiché côté JS dès que l'étudiant réussit tous les tests (voir exercise.js). Ça ne change
    rien niveau sécurité : comme déjà noté dans le README, un étudiant curieux pouvait de toute
    façon inspecter cette réponse réseau et y trouver le corrigé, même avant ce changement."""
    exercise = get_object_or_404(Exercise, id=exercise_id)
    if not exercise.is_visible_for(request.user):
        raise Http404  # exercice non ouvert à sa classe : ni tests ni corrigé
    solution = exercise.sql_solution if exercise.kind == exercise.SQL else exercise.solution_code
    payload = {
        "starter_code": exercise.starter_code,
        "test_code": exercise.build_test_code(),
        "solution_code": solution,
    }
    # Mode pas à pas (voir stepper.js) : les appels des cas de test sous forme de code Python
    # (ex: "puissance(2, 3)"), pour que le pas à pas puisse exécuter la fonction de l'étudiant
    # sur l'un d'eux. Seulement pour qui a accès au pas à pas.
    if pas_a_pas_autorise(request.user) and exercise.kind != exercise.SQL:
        payload["step_calls"] = _step_calls(exercise)
    return JsonResponse(payload)


def _step_calls(exercise):
    """Un appel par cas de test valide, ex: ["puissance(2, 3)", "puissance(5, 0)"]. Même
    lecture des arguments que Exercise._build_python_test_code : un cas dont les arguments
    sont invalides est simplement ignoré ici (le test, lui, le signale à l'étudiant)."""
    import ast

    calls = []
    for tc in exercise.test_cases.order_by("order", "id"):
        try:
            parsed = ast.literal_eval(tc.args)
        except Exception:
            continue
        if not isinstance(parsed, (list, tuple)):
            continue
        calls.append(f"{exercise.function_name}({', '.join(repr(a) for a in parsed)})")
    return calls


@login_required
@csrf_protect
def submit_result(request, exercise_id):
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    exercise = get_object_or_404(Exercise, id=exercise_id)
    if not exercise.is_visible_for(request.user):
        raise Http404

    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return HttpResponseBadRequest("JSON invalide")
        if not isinstance(payload, dict):
            return HttpResponseBadRequest("Objet JSON attendu")
        submitted_code = payload.get("code", "")
        if not isinstance(submitted_code, str):
            return HttpResponseBadRequest("code invalide")
        success = bool(payload.get("success", False))
        is_attempt = bool(payload.get("is_attempt", False))
        try:
            time_seconds = max(0, min(int(payload.get("time_seconds") or 0), TEMPS_MAX_PAR_ENVOI_SECONDES))
        except (TypeError, ValueError):
            return HttpResponseBadRequest("time_seconds invalide")
    else:
        # navigator.sendBeacon() envoie les données au format formulaire classique
        # (application/x-www-form-urlencoded), pas en JSON — utilisé pour la sauvegarde
        # automatique au départ de la page (voir exercise.js), plus fiable que fetch
        # à ce moment précis car le navigateur garantit d'essayer d'envoyer la requête
        # même si la page se ferme juste après l'appel.
        submitted_code = request.POST.get("code", "")
        success = request.POST.get("success") in ("true", "1", "True")
        is_attempt = request.POST.get("is_attempt") in ("true", "1", "True")
        try:
            time_seconds = max(0, min(int(request.POST.get("time_seconds") or 0), TEMPS_MAX_PAR_ENVOI_SECONDES))
        except ValueError:
            return HttpResponseBadRequest("time_seconds invalide")

    Result.objects.create(
        user=request.user,
        exercise=exercise,
        submitted_code=submitted_code,
        success=success,
        is_attempt=is_attempt,
        time_seconds=time_seconds,
    )
    return JsonResponse({"ok": True})


@login_required
def hint_viewed(request, hint_id):
    """Enregistre qu'un indice a été révélé à l'étudiant (clic sur le bouton "Indice"),
    voir HintReveal. get_or_create plutôt que create : si le même clic est renvoyé deux fois
    (ex: double appel réseau), on ne compte l'indice qu'une seule fois."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    hint = get_object_or_404(Hint, id=hint_id)
    HintReveal.objects.get_or_create(user=request.user, hint=hint)
    return JsonResponse({"ok": True})


@login_required
@csrf_protect
def demander_aide(request, exercise_id):
    """Endpoint JSON appelé depuis exercise_detail (bouton "Demander de l'aide à un prof") :
    enregistre le code actuel de l'étudiant, plus un commentaire optionnel. Remplace toute
    demande déjà en attente de ce même élève sur ce même exercice (voir DemandeAide.envoyer),
    plutôt que d'en empiler une deuxième."""
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    exercise = get_object_or_404(Exercise, id=exercise_id)
    payload = json.loads(request.body.decode("utf-8"))
    code_soumis = payload.get("code", "")
    commentaire = (payload.get("commentaire") or "").strip()
    demande = DemandeAide.envoyer(
        eleve=request.user, exercise=exercise, code_soumis=code_soumis, commentaire=commentaire,
    )
    from anki_review.notifications import prevenir_demande_aide
    prevenir_demande_aide(demande)
    return JsonResponse({"ok": True})


@login_required
def mes_demandes_aide(request):
    """Page élève : historique de ses demandes d'aide (en attente puis traitées), avec la
    réponse du prof une fois disponible. Pas de notification par email (comme pour le reste
    du site) : l'élève doit revenir consulter cette page lui-même.

    Ouvrir cette page éteint le témoin de notification (voir codexo/context_processors.py) :
    toute réponse pas encore vue est marquée vue ICI, avant le render, pour que le menu du
    haut de CETTE page reflète déjà l'état à jour."""
    DemandeAide.objects.filter(eleve=request.user, traite=True, reponse_vue=False).update(
        reponse_vue=True
    )
    demandes = (
        DemandeAide.objects.filter(eleve=request.user)
        .select_related("exercise", "exercise__theme")
    )
    return render(request, "exercises/mes_demandes_aide.html", {"demandes": demandes})


@staff_member_required
def demandes_aide(request):
    """Page prof : liste de TOUTES les demandes d'aide, tous élèves confondus (tous les profs
    voient tout), les demandes en attente affichées en premier."""
    demandes = (
        DemandeAide.objects.all()
        .select_related("eleve", "exercise", "exercise__theme", "traite_par")
        .order_by("traite", "-date_demande")
    )
    return render(request, "exercises/demandes_aide.html", {"demandes": demandes})


@staff_member_required
def demande_aide_detail(request, demande_id):
    """Page prof : voir le code soumis et le commentaire éventuel d'une demande d'aide
    précise, le tester soi-même (même mécanisme Pyodide côté navigateur que la page
    exercice, voir static/js/demande_aide_test.js — mais SANS jamais appeler submit_result,
    pour ne pas créer un Result parasite sous le compte du prof), puis répondre à l'élève."""
    demande = get_object_or_404(DemandeAide, id=demande_id)
    if request.method == "POST":
        reponse = request.POST.get("reponse", "").strip()
        if reponse:
            demande.repondre(reponse, request.user)
            from anki_review.notifications import prevenir_reponse_aide
            prevenir_reponse_aide(demande)
            messages.success(request, "Réponse envoyée à l'élève.")
            return redirect("demandes_aide")
        messages.error(request, "La réponse ne peut pas être vide.")
    return render(request, "exercises/demande_aide_detail.html", {"demande": demande})


def _stats_row(user, exercise, label):
    """Construit une ligne de la page de stats pour un couple (user, exercise) donné.
    Chaque indicateur est calculé INDÉPENDAMMENT des autres (pas de logique croisée du
    type "réussi si a vu le corrigé") : ce sont des faits distincts qu'on affiche côte à côte."""
    results = Result.objects.filter(user=user, exercise=exercise)
    reussi = results.filter(success=True).exists()
    nb_essais = results.filter(is_attempt=True).count()
    temps_total = results.aggregate(total=Sum("time_seconds"))["total"] or 0
    nb_indices = HintReveal.objects.filter(user=user, hint__exercise=exercise).count()
    nb_abandons = Abandonment.objects.filter(user=user, exercise=exercise).count()
    # Pas à pas : somme des clics Avancer/Reculer (même définition que la page Trafic),
    # et non le nombre d'ouvertures de la page.
    nb_pas_a_pas = StepperUsage.objects.filter(user=user, exercise=exercise).aggregate(total=Sum("steps"))["total"] or 0
    return {
        "label": label,
        "reussi": reussi,
        "nb_essais": nb_essais,
        "temps_total": temps_total,
        "nb_indices": nb_indices,
        "nb_abandons": nb_abandons,
        "nb_pas_a_pas": nb_pas_a_pas,
        # Gardé pour stats.html (colonne "Corrigé vu"), maintenant dérivé de nb_abandons
        # plutôt que d'une requête .exists() séparée sur la même table.
        "corrige_vu": nb_abandons > 0,
    }


@staff_member_required
def stats(request):
    """Page de statistiques réservée aux membres de l'équipe (admin/staff), avec bascule
    "par étudiant" (une ligne par exercice, regroupées par thème dans un menu déroulant) /
    "par exercice" (une ligne par étudiant, tableau plat), et un filtre optionnel par classe."""
    mode = request.GET.get("mode", "student")
    if mode not in ("student", "exercise"):
        mode = "student"

    classes = Classe.objects.all()
    classe_id = request.GET.get("classe_id")
    selected_classe = get_object_or_404(Classe, id=classe_id) if classe_id else None

    # role=ELEVE plutôt que is_staff=False : plus fiable, et ça n'exclut pas à tort
    # un compte qu'on aurait manuellement passé staff sans le déclarer prof.
    students = User.objects.filter(role=User.ELEVE)
    if selected_classe:
        students = students.filter(classe=selected_classe)
    # Tri par nom d'affichage plutôt que par email : les élèves importés par CSV
    # n'ont plus d'email du tout depuis la refonte du 06/09/2026 (voir
    # contexte-technique.md), un tri par email les laisserait dans un ordre non
    # déterministe (valeurs NULL).
    students = students.order_by("display_name", "identifiant")

    exercises = Exercise.objects.select_related("theme").order_by("theme__order", "order")

    selected_student = None
    selected_exercise = None
    rows = []
    grouped_rows = []

    if mode == "student":
        student_id = request.GET.get("student_id")
        if student_id:
            selected_student = get_object_or_404(User, id=student_id)
            exercises_list = list(exercises)
            # Le label ne contient plus que le titre de l'exercice (pas le nom du thème,
            # celui-ci devient l'en-tête du groupe déroulant, voir template).
            student_rows = [
                _stats_row(selected_student, exercise, label=exercise.title)
                for exercise in exercises_list
            ]
            # itertools.groupby exige que les éléments à regrouper soient déjà consécutifs
            # pour une même clé : c'est garanti ici puisque exercises_list est trié par
            # theme__order (voir la queryset "exercises" ci-dessus).
            paired = zip(exercises_list, student_rows)
            for theme, group in itertools.groupby(paired, key=lambda pair: pair[0].theme):
                theme_rows = [row for _exercise, row in group]
                grouped_rows.append({
                    "theme_name": theme.name,
                    "rows": theme_rows,
                    "total": len(theme_rows),
                    "done": sum(1 for row in theme_rows if row["reussi"]),
                })
    else:
        exercise_id = request.GET.get("exercise_id")
        if exercise_id:
            selected_exercise = get_object_or_404(Exercise, id=exercise_id)
            for student in students:
                rows.append(_stats_row(student, selected_exercise, label=student.display_name or student.identifiant))

    return render(
        request,
        "exercises/stats.html",
        {
            "mode": mode,
            "students": students,
            "exercises": exercises,
            "classes": classes,
            "selected_classe": selected_classe,
            "selected_student": selected_student,
            "selected_exercise": selected_exercise,
            "rows": rows,
            "grouped_rows": grouped_rows,
        },
    )


# Périodes proposées sur la page Trafic (en jours) — la première est celle
# affichée par défaut.
PERIODES_TRAFIC = [30, 7, 90]


@staff_member_required
def trafic(request):
    """
    Page réservée aux profs : pour chaque jour de la période, le nombre de
    tentatives, d'exercices terminés (réussis) et d'abandons (corrigé
    consulté), de cours vus (pages « Rappels », avec la somme des parts vues, chacune
    entre 0 et 1) et de pas à pas, avec le détail par étudiant dans une liste déroulante.

    Les tentatives et les abandons sont des événements : ils comptent à chaque
    fois qu'ils se produisent. En revanche un exercice n'est compté "fini"
    qu'UNE fois par étudiant, le jour de sa première réussite (les clics
    suivants sur "Vérifier" sur un exercice déjà réussi ne comptent pas), ce
    qui reste cohérent avec "Statistiques" (exercices distincts réussis).
    Seuls apparaissent les
    jours et les étudiants ayant eu au moins un événement ; l'activité du
    staff n'est pas comptée. Les jours sont découpés à l'heure de Paris
    (TruncDate suit TIME_ZONE).
    """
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

    # jour -> {"totaux": {type: nb}, "etudiants": {user_id: {type: nb}}}
    types = ["tentative", "fini", "abandon", "pas_a_pas", "cours", "cours_somme"]
    jours = {}

    def _ajouter(lignes, type_):
        for ligne in lignes:
            jour = jours.setdefault(ligne["jour"], {"totaux": dict.fromkeys(types, 0), "etudiants": {}})
            jour["totaux"][type_] += ligne["nb"]
            compteurs = jour["etudiants"].setdefault(ligne["user_id"], dict.fromkeys(types, 0))
            compteurs[type_] += ligne["nb"]

    tentatives = (
        Result.objects.filter(created_at__gte=debut, is_attempt=True, user__is_staff=False)
        .annotate(jour=TruncDate("created_at"))
        .values("jour", "user_id")
        .annotate(nb=Count("id"))
    )
    _ajouter(tentatives, "tentative")

    # Première réussite de chaque couple (étudiant, exercice), calculée sur TOUT
    # l'historique puis filtrée sur la période : un exercice réussi avant le début
    # de la période et revalidé depuis ne doit pas compter comme "fini" dans la période.
    premieres_reussites = (
        Result.objects.filter(is_attempt=True, success=True, user__is_staff=False)
        .values("user_id", "exercise_id")
        .annotate(premiere=Min("created_at"))
        .filter(premiere__gte=debut)
    )
    finis_par_jour = {}
    for ligne in premieres_reussites:
        # Jour à l'heure de Paris, comme TruncDate pour les autres indicateurs.
        cle = (timezone.localtime(ligne["premiere"]).date(), ligne["user_id"])
        finis_par_jour[cle] = finis_par_jour.get(cle, 0) + 1
    _ajouter(
        [{"jour": jour, "user_id": uid, "nb": nb} for (jour, uid), nb in finis_par_jour.items()],
        "fini",
    )

    abandons = (
        Abandonment.objects.filter(created_at__gte=debut, user__is_staff=False)
        .annotate(jour=TruncDate("created_at"))
        .values("jour", "user_id")
        .annotate(nb=Count("id"))
    )
    _ajouter(abandons, "abandon")

    # Pas à pas : somme des clics Avancer/Reculer (et non le nombre d'ouvertures de la page).
    pas_a_pas = (
        StepperUsage.objects.filter(created_at__gte=debut, user__is_staff=False)
        .annotate(jour=TruncDate("created_at"))
        .values("jour", "user_id")
        .annotate(nb=Sum("steps"))
    )
    _ajouter(pas_a_pas, "pas_a_pas")

    # Cours : une ligne LectureRappels par (étudiant, thème, jour), de progression entre 0 et 1.
    # « cours » = nombre de cours vus ce jour-là ; « cours_somme » = somme de leurs progressions.
    lectures = (
        LectureRappels.objects.filter(
            jour__gte=aujourd_hui - timedelta(days=periode - 1), progression__gt=0, user__is_staff=False,
        )
        .values("jour", "user_id")
        .annotate(nb=Count("id"), somme=Sum("progression"))
    )
    for ligne in lectures:
        jour = jours.setdefault(ligne["jour"], {"totaux": dict.fromkeys(types, 0), "etudiants": {}})
        compteurs = jour["etudiants"].setdefault(ligne["user_id"], dict.fromkeys(types, 0))
        for cible in (jour["totaux"], compteurs):
            cible["cours"] += ligne["nb"]
            cible["cours_somme"] += ligne["somme"]

    # Une seule requête pour les noms (et classes) de tous les étudiants concernés.
    ids = {uid for jour in jours.values() for uid in jour["etudiants"]}
    etudiants = {u.id: u for u in User.objects.filter(id__in=ids).select_related("classe")}

    jours_affiches = []
    for date_jour in sorted(jours, reverse=True):
        jour = jours[date_jour]
        detail = [
            {"etudiant": etudiants[uid], **compteurs}
            for uid, compteurs in jour["etudiants"].items()
            if uid in etudiants
        ]
        # Tri par classe puis par nom, pour retrouver facilement un élève.
        detail.sort(key=lambda d: (
            d["etudiant"].classe.name if d["etudiant"].classe else "",
            str(d["etudiant"]).lower(),
        ))
        jours_affiches.append({"date": date_jour, "totaux": jour["totaux"], "detail": detail})

    return render(request, "exercises/trafic.html", {
        "jours": jours_affiches,
        "periode": periode,
        "periodes": sorted(PERIODES_TRAFIC),
        "aujourd_hui": aujourd_hui,
    })


@staff_member_required
def classe_visibility(request):
    """Page dédiée pour régler, classe par classe, quels thèmes/exercices sont visibles.
    Cocher un thème coche automatiquement tous ses exercices, et réciproquement décocher un
    thème décoche tous ses exercices (cascade descendante côté JS). Cocher un exercice isolé
    recoche aussi son thème (cascade montante) sans toucher aux autres exercices du thème ;
    décocher le DERNIER exercice encore coché d'un thème décoche également le thème (symétrie).
    L'état réellement enregistré reste indépendant par thème/exercice (voir
    Theme/Exercise.enabled_for_classes) : c'est uniquement l'INTERFACE qui applique ces
    règles de cascade avant l'envoi du formulaire."""
    classes = Classe.objects.all()
    selected_classe = None
    themes_data = None

    if request.method == "POST":
        classe_id = request.POST.get("classe_id")
        selected_classe = get_object_or_404(Classe, id=classe_id)

        # Les checkboxes NON cochées n'apparaissent pas du tout dans request.POST :
        # ce qui est absent de ces deux listes doit donc être désactivé pour cette classe.
        enabled_theme_ids = set(request.POST.getlist("themes"))
        enabled_exercise_ids = set(request.POST.getlist("exercises"))

        for theme in Theme.objects.all():
            if str(theme.id) in enabled_theme_ids:
                theme.enabled_for_classes.add(selected_classe)
            else:
                theme.enabled_for_classes.remove(selected_classe)

        for exercise in Exercise.objects.all():
            if str(exercise.id) in enabled_exercise_ids:
                exercise.enabled_for_classes.add(selected_classe)
            else:
                exercise.enabled_for_classes.remove(selected_classe)

        messages.success(request, f"Visibilité mise à jour pour « {selected_classe.name} ».")
        return redirect(f"{request.path}?classe_id={selected_classe.id}")

    total_enabled = 0
    total_exercises = 0

    classe_id = request.GET.get("classe_id")
    if classe_id:
        selected_classe = get_object_or_404(Classe, id=classe_id)
        themes_data = []
        for theme in Theme.objects.prefetch_related("exercises", "enabled_for_classes"):
            theme_enabled_ids = set(theme.enabled_for_classes.values_list("id", flat=True))
            exercises_data = [
                {
                    "exercise": ex,
                    "enabled": selected_classe.id in set(ex.enabled_for_classes.values_list("id", flat=True)),
                }
                for ex in theme.exercises.all().prefetch_related("enabled_for_classes")
            ]
            enabled_count = sum(1 for ex_item in exercises_data if ex_item["enabled"])
            total_enabled += enabled_count
            total_exercises += len(exercises_data)
            themes_data.append({
                "theme": theme,
                "enabled": selected_classe.id in theme_enabled_ids,
                "exercises": exercises_data,
                "enabled_count": enabled_count,
                "total_count": len(exercises_data),
            })

    return render(
        request,
        "exercises/visibility.html",
        {
            "classes": classes,
            "selected_classe": selected_classe,
            "themes": themes_data,
            "total_enabled": total_enabled,
            "total_exercises": total_exercises,
        },
    )


# Nombre de lignes les plus récentes affichées sur la page "journal" (voir ci-dessous).
JOURNAL_NB_LIGNES_AFFICHEES = 500


@superuser_required
def journal(request):
    """Page (superusers uniquement) affichant les dernières lignes du fichier de
    log serveur (django.log, voir LOGGING dans settings.py). Ce logger ne reçoit
    que les avertissements/erreurs (django.request >= WARNING : 4xx et 5xx), donc
    un fichier vide ou très court est normal si le site fonctionne sans accroc —
    ce n'est pas un journal de toutes les requêtes."""
    log_path = settings.LOG_DIR / "django.log"

    lignes = []
    taille_octets = 0
    if log_path.exists():
        taille_octets = log_path.stat().st_size
        with open(log_path, encoding="utf-8", errors="replace") as f:
            toutes_les_lignes = f.readlines()
        lignes = toutes_les_lignes[-JOURNAL_NB_LIGNES_AFFICHEES:]
        lignes.reverse()  # la plus récente en premier

    # Anciens fichiers conservés par la rotation (RotatingFileHandler, voir
    # settings.py) : juste signalés (nom + taille), pas affichés ici.
    fichiers_rotation = []
    for i in range(1, 6):
        chemin = settings.LOG_DIR / f"django.log.{i}"
        if chemin.exists():
            fichiers_rotation.append({
                "nom": chemin.name,
                "taille_ko": round(chemin.stat().st_size / 1024, 1),
            })

    return render(
        request,
        "exercises/journal.html",
        {
            "contenu": "".join(lignes),
            "nb_lignes_affichees": len(lignes),
            "tronque": len(lignes) >= JOURNAL_NB_LIGNES_AFFICHEES,
            "taille_ko": round(taille_octets / 1024, 1),
            "fichiers_rotation": fichiers_rotation,
        },
    )
