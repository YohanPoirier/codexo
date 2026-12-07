import os

from django.conf import settings
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone


class Theme(models.Model):
    # verbose_name sur chaque champ : sans lui, Django affiche dans l'admin le nom technique
    # du champ tel quel (ex: "Order", "Sql setup") — en anglais, puisque c'est la langue du
    # code. Ajouté systématiquement ici pour que la page d'admin soit entièrement en français
    # (sauf termes usuels en info, ex: "slug", "SQL").
    name = models.CharField("nom", max_length=100)
    slug = models.SlugField(unique=True)
    description = models.TextField(blank=True)
    order = models.PositiveIntegerField("ordre", default=0)
    sql_setup = models.TextField(
        "script SQL",
        blank=True,
        help_text=(
            "[SQL] Base de données partagée par défaut pour tous les exercices SQL de ce thème "
            "(instructions CREATE TABLE + INSERT). Un exercice peut définir son propre 'sql_setup' "
            "pour utiliser des données différentes ponctuellement, sinon celui du thème est utilisé. "
            "Ajouter des commentaires SQL ('-- texte') après une table ou une colonne pour "
            "qu'ils apparaissent dans le résumé de schéma affiché aux étudiants."
        ),
    )
    # Pas de help_text ici : la description du bloc "Visibilité par classe" (voir
    # exercises/admin.py) dit déjà tout — un help_text ici ferait doublon (texte quasi
    # identique répété une deuxième fois juste sous le champ).
    enabled_for_classes = models.ManyToManyField(
        "accounts.Classe",
        verbose_name="classes",
        related_name="enabled_themes",
        blank=True,
    )
    rappels = models.TextField(
        "rappels de cours",
        blank=True,
        help_text=(
            "Rappels de cours du thème, en Markdown. Laisser vide = pas de ligne « Rappels » "
            "dans la liste des exercices. Formules : $…$ (dans une ligne) et $$…$$ (centrées). "
            "Images : les ajouter dans le bloc « Images des rappels » plus bas, puis les insérer "
            "avec ![légende](nom-du-fichier.png). Code exécutable par l'étudiant : bloc de code "
            "ouvert par ```python exec (un bloc ```python normal reste du simple affichage)."
        ),
    )

    class Meta:
        ordering = ["order", "name"]
        verbose_name = "thème"
        verbose_name_plural = "thèmes"

    def __str__(self):
        return self.name

    def save(self, *args, skip_reorder=False, **kwargs):
        # Réordonnancement automatique : quand on change l'"order" d'un thème EXISTANT,
        # on décale les autres thèmes situés entre l'ancienne et la nouvelle position,
        # pour ne jamais se retrouver avec deux thèmes sur le même "order" (ce qui
        # arriverait sinon en cas de simple modification manuelle dans l'admin).
        #
        # skip_reorder=True désactive ce décalage : utilisé par seed_exercises.py, qui
        # réaffecte déjà explicitement l'"order" de TOUS les thèmes dans la même boucle.
        # Sans ce contournement, chaque affectation déclencherait un décalage en cascade
        # des AUTRES thèmes, qui se marcherait dessus au fil des itérations suivantes et
        # donnerait un résultat final imprévisible.
        if self.pk is not None and not skip_reorder:
            try:
                old_order = Theme.objects.get(pk=self.pk).order
            except Theme.DoesNotExist:
                old_order = None

            if old_order is not None and old_order != self.order:
                if self.order > old_order:
                    # Le thème descend dans la liste : tout ce qui était entre son
                    # ancienne et sa nouvelle position remonte d'un cran pour lui
                    # laisser la place.
                    Theme.objects.filter(
                        order__gt=old_order, order__lte=self.order
                    ).exclude(pk=self.pk).update(order=models.F("order") - 1)
                else:
                    # Le thème remonte dans la liste : tout ce qui était entre sa
                    # nouvelle et son ancienne position redescend d'un cran.
                    Theme.objects.filter(
                        order__gte=self.order, order__lt=old_order
                    ).exclude(pk=self.pk).update(order=models.F("order") + 1)

        super().save(*args, **kwargs)

    @property
    def schema_summary(self):
        """Résumé auto-généré (tables/colonnes/extrait de données) de la base SQL
        partagée de ce thème, pour affichage aux étudiants. Voir schema_utils.py."""
        from .schema_utils import summarize_sql_setup
        return summarize_sql_setup(self.sql_setup)

    def is_visible_for(self, user):
        """True si ce thème doit être affiché pour `user`. Un prof (pas de classe
        assignée) voit toujours tout, pour pouvoir prévisualiser/tester le contenu."""
        if not user.is_authenticated or user.classe_id is None:
            return True
        return any(c.id == user.classe_id for c in self.enabled_for_classes.all())


def _chemin_image_rappel(instance, filename):
    # Un dossier par thème : deux thèmes peuvent ainsi avoir chacun un « schema.png ».
    return f"rappels/{instance.theme.slug}/{filename}"


class RappelImage(models.Model):
    """Image (photo, schéma PNG/SVG…) utilisable dans les rappels de cours d'un thème.
    Dans le Markdown, on l'insère par son nom de fichier : ![légende](schema.svg) — voir
    templatetags/rappels.py, qui remplace ce nom par l'adresse réelle du fichier."""

    theme = models.ForeignKey(
        Theme, verbose_name="thème", related_name="rappel_images", on_delete=models.CASCADE
    )
    fichier = models.FileField(
        "fichier",
        upload_to=_chemin_image_rappel,
        validators=[
            FileExtensionValidator(["png", "jpg", "jpeg", "gif", "webp", "svg"]),
        ],
    )

    class Meta:
        verbose_name = "image des rappels"
        verbose_name_plural = "images des rappels"
        ordering = ["fichier"]

    def __str__(self):
        return self.nom

    @property
    def nom(self):
        """Nom du fichier seul (celui à écrire dans le Markdown). Peut différer du nom du
        fichier envoyé si un fichier de même nom existait déjà : Django ajoute alors un suffixe."""
        return os.path.basename(self.fichier.name)


class Exercise(models.Model):
    PYTHON = "python"
    SQL = "sql"
    KIND_CHOICES = [
        (PYTHON, "Python (fonction)"),
        (SQL, "SQL (requête)"),
    ]

    theme = models.ForeignKey(Theme, verbose_name="thème", related_name="exercises", on_delete=models.CASCADE)
    title = models.CharField("titre", max_length=150)
    slug = models.SlugField()
    order = models.PositiveIntegerField("ordre", default=0)
    statement = models.TextField(
        "énoncé", help_text="Énoncé de l'exercice (Markdown simple accepté)."
    )
    kind = models.CharField("type", max_length=10, choices=KIND_CHOICES, default=PYTHON)
    starter_code = models.TextField(
        "code de départ",
        blank=True,
        help_text="Code de départ affiché dans l'éditeur (l'en-tête de la fonction, ou un commentaire SQL).",
    )

    # --- Champs pour les exercices Python (kind=PYTHON) ---
    function_name = models.CharField(
        "nom de la fonction",
        max_length=100,
        blank=True,
        help_text="[Python] Nom de la fonction que l'étudiant doit écrire (ex: 'triple').",
    )
    solution_code = models.TextField(
        "code de correction",
        blank=True,
        help_text=(
            "[Python] Code de correction : une implémentation complète et correcte de la fonction. "
            "Le résultat attendu de chaque test (ci-dessous) est calculé automatiquement en "
            "exécutant ce code."
        ),
    )
    require_recursive = models.BooleanField(
        "récursivité exigée",
        default=False,
        help_text=(
            "[Python] Si coché, on vérifie en plus (analyse statique du code, sans l'exécuter) "
            "que la fonction de l'étudiant s'appelle bien elle-même — sinon l'exercice est refusé "
            "même si le résultat renvoyé est correct."
        ),
    )
    extra_test_code = models.TextField(
        "code de test supplémentaire",
        blank=True,
        help_text=(
            "[Python] Optionnel : code de test supplémentaire, exécuté après les tests habituels. "
            "Peut appeler __FN__(...) (remplacé automatiquement par le nom de la fonction de "
            "l'étudiant) et doit ajouter ses propres résultats à __RESULTS__ sous la forme "
            "(booléen_reussite, message, sortie_console) — voir les exercices existants pour "
            "des exemples (ex: vérifier qu'une structure de données n'est pas partagée par erreur, "
            "ou qu'une construction du langage précise n'est pas utilisée)."
        ),
    )

    # --- Champs pour les exercices SQL (kind=SQL) ---
    sql_setup = models.TextField(
        "script SQL",
        blank=True,
        help_text=(
            "[SQL] Optionnel : instructions SQL (CREATE TABLE + INSERT) propres à CET exercice, "
            "en cas de données différentes de celles du thème. Laisser vide pour réutiliser "
            "automatiquement le 'sql_setup' défini sur le thème."
        ),
    )
    sql_solution = models.TextField(
        "solution SQL",
        blank=True,
        help_text=(
            "[SQL] La requête SQL correcte. Le résultat attendu est calculé automatiquement en "
            "l'exécutant sur les données de sql_setup, puis comparé à la requête de l'étudiant."
        ),
    )

    # Pas de help_text ici : la description du bloc "Visibilité par classe" (voir
    # exercises/admin.py) dit déjà tout — voir la même remarque sur Theme.enabled_for_classes.
    enabled_for_classes = models.ManyToManyField(
        "accounts.Classe",
        verbose_name="classes",
        related_name="enabled_exercises",
        blank=True,
    )

    class Meta:
        ordering = ["theme__order", "order"]
        unique_together = ("theme", "slug")
        verbose_name = "exercice"
        verbose_name_plural = "exercices"

    def __str__(self):
        return f"{self.theme.name} — {self.title}"

    @property
    def effective_sql_setup(self):
        """Le sql_setup à utiliser : celui de l'exercice s'il est défini, sinon celui du thème."""
        return self.sql_setup or self.theme.sql_setup

    @property
    def schema_summary(self):
        """Résumé auto-généré (tables/colonnes/extrait de données) de la base de CET exercice SQL
        (sa propre base s'il en a une, sinon celle de son thème), affiché sous l'énoncé. Voir
        schema_utils.py. None pour un exercice qui n'est pas SQL."""
        if self.kind != self.SQL:
            return None
        from .schema_utils import summarize_sql_setup
        return summarize_sql_setup(self.effective_sql_setup)

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.kind == self.PYTHON:
            if not self.function_name or not self.solution_code:
                raise ValidationError(
                    "Un exercice Python doit avoir un 'function_name' et un 'solution_code'."
                )
        elif self.kind == self.SQL:
            if not self.effective_sql_setup:
                raise ValidationError(
                    "Un exercice SQL doit avoir un 'sql_setup' (sur l'exercice ou sur son thème) "
                    "et une 'sql_solution'."
                )
            if not self.sql_solution:
                raise ValidationError("Un exercice SQL doit avoir une 'sql_solution'.")

    def is_visible_for(self, user):
        """True si cet exercice doit être affiché : il faut à la fois que le thème
        soit visible ET que l'exercice lui-même le soit pour la classe de l'utilisateur."""
        if not user.is_authenticated or user.classe_id is None:
            return True
        if not self.theme.is_visible_for(user):
            return False
        return any(c.id == user.classe_id for c in self.enabled_for_classes.all())

    def build_test_code(self):
        if self.kind == self.SQL:
            return self._build_sql_test_code()
        return self._build_python_test_code()

    def _build_recursion_check(self, fn):
        """Génère le fragment de code (chaîne Python, vide si non applicable) qui vérifie que
        la fonction __STUDENT_CODE__ soumise par l'étudiant est bien récursive, quand ce
        contrôle est activé sur CET exercice (champ require_recursive).

        Contrôle PUREMENT STATIQUE (analyse du texte du code via le module ast, pas de son
        exécution) : on cherche, dans le corps de la fonction nommée `fn`, un appel (ast.Call)
        qui se nomme lui-même. Limite connue et acceptée : un appel récursif placé dans une
        branche jamais exécutée (ex: 'if False:') validerait quand même ce contrôle — jugé
        marginal comparé à la simplicité de l'approche pour un usage pédagogique.

        Si la fonction n'est pas jugée récursive, une entrée d'échec est ajoutée à
        __RESULTS__, au même titre qu'un test raté classique."""
        if not self.require_recursive:
            return ""

        message = (
            f"Cet exercice doit être résolu avec une fonction récursive : {fn} doit "
            "s'appeler elle-même dans son propre code."
        )

        lines = [
            "try:",
            "    _arbre_etudiant = ast.parse(__STUDENT_CODE__)",
            "except SyntaxError:",
            "    _arbre_etudiant = None",
            "_est_recursif = False",
            "if _arbre_etudiant is not None:",
            "    for _noeud in ast.walk(_arbre_etudiant):",
            f"        if isinstance(_noeud, ast.FunctionDef) and _noeud.name == {fn!r}:",
            "            for _sous_noeud in ast.walk(_noeud):",
            "                if (isinstance(_sous_noeud, ast.Call)",
            "                        and isinstance(_sous_noeud.func, ast.Name)",
            f"                        and _sous_noeud.func.id == {fn!r}):",
            "                    _est_recursif = True",
            "if not _est_recursif:",
            f"    __RESULTS__.append((False, {message!r}, \"\"))",
        ]
        return "\n".join(lines) + "\n"

    def _build_python_test_code(self):
        """Génère le code de test pour un exercice Python : appelle solution_code pour calculer
        l'attendu de chaque TestCase, puis compare à ce que produit la fonction de l'étudiant.

        Chaque entrée de __RESULTS__ est un triplet (ok, message, prints) : 'prints' contient
        tout ce que l'étudiant a affiché avec print() pendant CET appel précis, pour l'aider à
        se débugger (affiché ensuite dans un menu déroulant côté interface)."""
        import ast
        import json as _json

        fn = self.function_name
        cases_payload = []
        parse_errors = []

        for tc in self.test_cases.order_by("order", "id"):
            try:
                parsed = ast.literal_eval(tc.args)
                if not isinstance(parsed, (list, tuple)):
                    raise ValueError("les arguments doivent former une liste, ex: [2, 3]")
                cases_payload.append({"args": list(parsed)})
            except Exception as e:
                parse_errors.append(f"Test #{tc.order} : args invalide ({e})")

        cases_json = _json.dumps(cases_payload, ensure_ascii=False)
        errors_json = _json.dumps(parse_errors, ensure_ascii=False)
        solution_json = _json.dumps(self.solution_code or "", ensure_ascii=False)
        recursion_check = self._build_recursion_check(fn)
        # extra_test_code est un bout de code écrit à la main pour CET exercice (voir le
        # help_text du champ) : on l'ajoute tel quel à la fin du test, avant le dernier
        # remplacement de __FN__ ci-dessous, qui s'applique donc aussi à lui.
        extra_test_code = self.extra_test_code.strip()
        if extra_test_code:
            extra_test_code += "\n"

        template = '''__RESULTS__ = []
import json as _json, io as _io, contextlib as _contextlib, ast, copy as _copy
def _decrire_erreur(e):
    # « IndexError: list index out of range (ligne 6) » : type, message, et ligne du code
    # de l'étudiant où l'erreur s'est produite. Les cadres du code de l'étudiant partagent
    # l'espace de noms de ce test (même globals) ; le premier cadre de la trace est ce test
    # lui-même, qu'on exclut. On garde le plus profond (là où l'erreur a vraiment eu lieu).
    _texte = type(e).__name__ + (": " + str(e) if str(e) else "")
    _tb = e.__traceback__
    _ce_test = _tb.tb_frame.f_code if _tb is not None else None
    _ligne = None
    while _tb is not None:
        if _tb.tb_frame.f_globals is globals() and _tb.tb_frame.f_code is not _ce_test:
            _ligne = _tb.tb_lineno
        _tb = _tb.tb_next
    if _ligne is not None:
        _texte += " (ligne " + str(_ligne) + ")"
    return _texte
%(recursion_check)s_cases = _json.loads(%(cases_json)r)
_parse_errors = _json.loads(%(errors_json)r)
for _err in _parse_errors:
    __RESULTS__.append((False, f"Erreur de configuration de l'exercice : {_err}", ""))
_solution_src = _json.loads(%(solution_json)r)
_solution_ns = {}
exec(_solution_src, _solution_ns)
for _case in _cases:
    _args = _case.get('args', [])
    _args_repr = ', '.join(repr(a) for a in _args)
    try:
        # Chacun reçoit sa PROPRE copie des arguments : un corrigé (ou une fonction d'élève)
        # qui modifie sa liste « en place » ne doit pas fausser l'autre appel ni le message.
        _attendu = _solution_ns['__FN__'](*_copy.deepcopy(_args))
    except Exception as e:
        __RESULTS__.append((False, f"Erreur dans le code de correction pour __FN__({_args_repr}) : {e}", ""))
        continue
    _out = _io.StringIO()
    try:
        with _contextlib.redirect_stdout(_out):
            _obtenu = __FN__(*_copy.deepcopy(_args))
        try:
            _ok = bool(_obtenu == _attendu)
        except (ValueError, TypeError):
            # __obtenu/_attendu sont des tableaux (ex: numpy) : la comparaison
            # élément par élément n'a pas de valeur booléenne unique. On repasse
            # par des listes Python, dont l'égalité EST un booléen unique.
            try:
                _ok = list(_obtenu) == list(_attendu)
            except Exception:
                _ok = False
        __RESULTS__.append((_ok, f"__FN__({_args_repr}) doit valoir {_attendu!r} (obtenu : {_obtenu!r})", _out.getvalue()))
    except Exception as e:
        __RESULTS__.append((False, f"__FN__({_args_repr}) a levé une erreur : {_decrire_erreur(e)}", _out.getvalue()))
%(extra_test_code)s''' % {
            "cases_json": cases_json,
            "errors_json": errors_json,
            "solution_json": solution_json,
            "recursion_check": recursion_check,
            "extra_test_code": extra_test_code,
        }

        return template.replace("__FN__", fn)

    def _build_sql_test_code(self):
        """Génère le code de test pour un exercice SQL : crée une base en mémoire depuis sql_setup,
        exécute sql_solution pour obtenir l'attendu, puis exécute la requête de l'étudiant
        (disponible dans __STUDENT_SQL__, texte brut non exécuté comme du Python) et compare.

        IMPORTANT : la comparaison NE trie PAS les lignes avant de comparer (contrairement à une
        version précédente qui faisait sorted(...) des deux côtés). Trier annulerait tout exercice
        portant sur ORDER BY, puisqu'une requête sans ORDER BY (ou avec le mauvais tri) donnerait
        alors le même résultat "trié" qu'une requête correcte. On compare donc les lignes dans
        l'ordre exact renvoyé par SQLite.

        Limite à connaître : pour une requête SANS ORDER BY, l'ordre des lignes n'est pas garanti
        par la norme SQL. En pratique, SQLite renvoie les lignes d'une requête simple (SELECT/WHERE
        sans jointure ni tri) dans l'ordre d'insertion, donc ça ne pose pas de problème ici — mais
        si un exercice sans ORDER BY se met à échouer de façon inexpliquée pour une requête
        pourtant correcte, c'est la première piste à vérifier."""
        import json as _json

        setup_json = _json.dumps(self.effective_sql_setup or "", ensure_ascii=False)
        solution_json = _json.dumps(self.sql_solution or "", ensure_ascii=False)

        return (
            "__RESULTS__ = []\n"
            "import sqlite3, json as _json\n"
            f"_setup_sql = _json.loads({setup_json!r})\n"
            f"_solution_sql = _json.loads({solution_json!r})\n"
            "\n"
            "def _run_query(sql_text):\n"
            "    _conn = sqlite3.connect(':memory:')\n"
            "    try:\n"
            "        _conn.executescript(_setup_sql)\n"
            "        _cur = _conn.cursor()\n"
            "        _cur.execute(sql_text)\n"
            "        _cols = [d[0] for d in _cur.description] if _cur.description else []\n"
            "        _rows = _cur.fetchall()\n"
            "        return _cols, _rows\n"
            "    finally:\n"
            "        _conn.close()\n"
            "\n"
            "try:\n"
            "    _attendu_cols, _attendu_rows = _run_query(_solution_sql)\n"
            "except Exception as e:\n"
            "    __RESULTS__.append((False, f\"Erreur dans la requête de correction : {e}\"))\n"
            "else:\n"
            "    try:\n"
            "        _obtenu_cols, _obtenu_rows = _run_query(__STUDENT_SQL__)\n"
            "    except Exception as e:\n"
            "        __RESULTS__.append((False, f\"Erreur dans ta requête SQL : {e}\"))\n"
            "    else:\n"
            "        # Comparaison SANS tri : l'ordre des lignes renvoyées compte, ce qui permet\n"
            "        # de vérifier un ORDER BY (voir docstring de cette méthode)\n"
            "        _ok = list(map(str, _obtenu_rows)) == list(map(str, _attendu_rows))\n"
            "        _msg = (\n"
            "            f\"{len(_attendu_rows)} ligne(s) attendue(s), {len(_obtenu_rows)} obtenue(s). \"\n"
            "            f\"Attendu (colonnes {_attendu_cols}) : {_attendu_rows[:5]}"
            "{'...' if len(_attendu_rows) > 5 else ''} | \"\n"
            "            f\"Obtenu (colonnes {_obtenu_cols}) : {_obtenu_rows[:5]}"
            "{'...' if len(_obtenu_rows) > 5 else ''}\"\n"
            "        )\n"
            "        __RESULTS__.append((_ok, _msg))\n"
        )


class Hint(models.Model):
    """Un indice optionnel pour un exercice, révélé progressivement à l'étudiant qui le demande
    (bouton "Voir un indice" côté interface, un indice à la fois, dans l'ordre)."""

    exercise = models.ForeignKey(Exercise, related_name="hints", on_delete=models.CASCADE)
    text = models.TextField(
        "texte",
        help_text="Texte de l'indice (Markdown simple accepté, comme pour l'énoncé).",
    )
    order = models.PositiveIntegerField("ordre", default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "indice"
        verbose_name_plural = "indices"

    def __str__(self):
        return f"{self.exercise.title} — indice #{self.order}"


class TestCase(models.Model):
    """Un cas de test individuel pour un exercice (toujours basé sur une fonction)."""

    exercise = models.ForeignKey(Exercise, related_name="test_cases", on_delete=models.CASCADE)
    args = models.TextField(
        "arguments",
        default="[]",
        help_text=(
            "Arguments à passer à la fonction, en syntaxe Python (pas JSON). "
            "Ex : [2, 3]  ou  ['bonjour']  ou  [True, None]  ou  [{'a': 1, 'b': 2}]  ou  [[1, 2, 3]]."
        ),
    )
    order = models.PositiveIntegerField("ordre", default=0)

    class Meta:
        ordering = ["order", "id"]
        verbose_name = "cas de test"
        verbose_name_plural = "cas de test"

    def clean(self):
        import ast
        from django.core.exceptions import ValidationError

        try:
            parsed = ast.literal_eval(self.args)
        except Exception as e:
            raise ValidationError({"args": f"Syntaxe Python invalide : {e}"})
        if not isinstance(parsed, (list, tuple)):
            raise ValidationError({"args": "Les arguments doivent former une liste, ex: [2, 3]"})

    def __str__(self):
        return f"{self.exercise.function_name}({self.args})"


class Abandonment(models.Model):
    """Enregistre qu'un étudiant a choisi d'abandonner un exercice pour voir la solution.
    Utilisé pour verrouiller une nouvelle tentative pendant ABANDON_LOCK_DURATION (voir
    exercises/views.py) : le temps de digérer la solution plutôt que de la recopier
    immédiatement pour valider l'exercice sans l'avoir vraiment compris."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="abandonments", on_delete=models.CASCADE)
    exercise = models.ForeignKey(Exercise, related_name="abandonments", on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} a abandonné {self.exercise} le {self.created_at:%d/%m/%Y %H:%M}"


class StepperUsage(models.Model):
    """Utilisation du mode pas à pas : nombre de clics sur Avancer/Reculer, envoyé par la
    page (static/js/stepper.js) quand on la quitte ou qu'elle passe en arrière-plan. Une
    ligne par envoi ; la page Trafic en fait la somme par jour et par étudiant."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="stepper_usages", on_delete=models.CASCADE)
    exercise = models.ForeignKey(Exercise, related_name="stepper_usages", on_delete=models.CASCADE)
    steps = models.PositiveIntegerField("étapes parcourues")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.user} : {self.steps} étape(s) de pas à pas sur {self.exercise}"


class LectureRappels(models.Model):
    """Part du cours (page « Rappels » d'un thème) vue à l'écran par un étudiant un jour donné.

    `progression` est comprise entre 0 et 1 : point le plus bas de la page des rappels atteint
    en la faisant défiler, rapporté à sa hauteur (static/js/rappels-lecture.js ; elle mesure ce
    qui est passé à l'écran, pas ce qui a été lu). Une ligne par (étudiant, thème, jour), qui
    garde le maximum de la journée ; la page Trafic en fait le nombre de cours vus et la somme
    des progressions, par jour et par étudiant."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="lectures_rappels", on_delete=models.CASCADE)
    theme = models.ForeignKey(Theme, related_name="lectures_rappels", on_delete=models.CASCADE)
    jour = models.DateField()
    progression = models.FloatField(validators=[MinValueValidator(0), MaxValueValidator(1)])

    class Meta:
        ordering = ["-jour"]
        constraints = [
            models.UniqueConstraint(fields=["user", "theme", "jour"], name="une_lecture_par_jour_et_theme"),
        ]

    def __str__(self):
        return f"{self.user} : {self.progression:.0%} des rappels de {self.theme} le {self.jour:%d/%m/%Y}"


class Result(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="results", on_delete=models.CASCADE)
    exercise = models.ForeignKey(Exercise, related_name="results", on_delete=models.CASCADE)
    submitted_code = models.TextField()
    success = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    is_attempt = models.BooleanField(
        default=False,
        help_text=(
            "True uniquement si cette ligne vient d'un clic sur \"Vérifier\" (une vraie tentative "
            "de résolution). False pour les sauvegardes automatiques (départ de page) ou manuelles "
            "(bouton disquette), qui créent aussi une ligne Result mais ne comptent pas comme un essai."
        ),
    )
    time_seconds = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Temps écoulé (en secondes), mesuré côté navigateur, depuis le dernier enregistrement "
            "pour cet exercice (ou depuis le chargement de la page si c'est le premier). Sommer ce "
            "champ sur toutes les lignes Result d'un couple (user, exercise) donne le temps total "
            "passé, même si l'étudiant a quitté puis repris l'exercice plusieurs fois."
        ),
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        status = "réussi" if self.success else "échoué"
        return f"{self.user} — {self.exercise} ({status})"


class HintReveal(models.Model):
    """Enregistre qu'un étudiant a révélé un indice donné (clic sur le bouton "Indice"),
    pour pouvoir compter combien d'indices il a consultés sur un exercice. unique_together
    évite qu'un même indice compte plusieurs fois si le clic est renvoyé plus d'une fois
    (l'étudiant ne peut de toute façon pas re-révéler un indice déjà affiché côté interface,
    mais cette contrainte protège aussi contre un double envoi réseau)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, related_name="hint_reveals", on_delete=models.CASCADE)
    hint = models.ForeignKey(Hint, related_name="reveals", on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        unique_together = ("user", "hint")

    def __str__(self):
        return f"{self.user} a vu l'indice #{self.hint.order} de {self.hint.exercise}"


class DemandeAide(models.Model):
    """Une demande d'aide envoyée par un étudiant bloqué sur un exercice : le code qu'il a
    soumis, accompagné d'un commentaire optionnel. Un prof peut ensuite tester ce code
    lui-même (page dédiée, voir demande_aide_detail dans views.py) puis répondre ; l'étudiant
    voit la réponse sur sa page "Mes demandes d'aide" — pas d'email, comme pour le reste du
    site (voir la refonte auth du 06/09/2026 dans contexte-technique.md).

    Un étudiant ne peut avoir qu'UNE SEULE demande en attente (traite=False) à la fois sur un
    même exercice : en renvoyer une nouvelle remplace la précédente au lieu d'en empiler une
    deuxième (voir la méthode de classe `envoyer` ci-dessous)."""

    eleve = models.ForeignKey(
        settings.AUTH_USER_MODEL, related_name="demandes_aide", on_delete=models.CASCADE
    )
    exercise = models.ForeignKey(Exercise, related_name="demandes_aide", on_delete=models.CASCADE)
    code_soumis = models.TextField()
    commentaire = models.TextField(blank=True)
    date_demande = models.DateTimeField(auto_now_add=True)
    traite = models.BooleanField(default=False)
    reponse = models.TextField(blank=True)
    traite_le = models.DateTimeField(null=True, blank=True)
    traite_par = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="demandes_aide_traitees",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )
    reponse_vue = models.BooleanField(
        default=False,
        help_text=(
            "True dès que l'élève a ouvert sa page \"Mes demandes d'aide\" après que la "
            "réponse a été envoyée (voir mes_demandes_aide dans views.py). Sert uniquement "
            "au petit témoin de notification dans le menu du haut — n'a aucun effet sur "
            "l'affichage de la réponse elle-même, toujours visible."
        ),
    )

    class Meta:
        ordering = ["-date_demande"]

    def __str__(self):
        statut = "traitée" if self.traite else "en attente"
        return f"{self.eleve} — {self.exercise} ({statut})"

    @classmethod
    def envoyer(cls, eleve, exercise, code_soumis, commentaire):
        """Crée une nouvelle demande, ou REMPLACE celle déjà en attente de cet élève sur ce
        même exercice (voir la docstring de la classe), plutôt que d'en empiler une deuxième."""
        existante = cls.objects.filter(eleve=eleve, exercise=exercise, traite=False).first()
        if existante is not None:
            existante.code_soumis = code_soumis
            existante.commentaire = commentaire
            existante.date_demande = timezone.now()
            existante.save(update_fields=["code_soumis", "commentaire", "date_demande"])
            return existante
        return cls.objects.create(
            eleve=eleve, exercise=exercise, code_soumis=code_soumis, commentaire=commentaire,
        )

    def repondre(self, reponse, prof):
        self.reponse = reponse
        self.traite = True
        self.traite_le = timezone.now()
        self.traite_par = prof
        self.save(update_fields=["reponse", "traite", "traite_le", "traite_par"])
