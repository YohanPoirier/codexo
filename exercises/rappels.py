"""Rendu HTML des « Rappels de cours » d'un thème (Theme.rappels, écrit en Markdown).

Par rapport aux énoncés d'exercices (voir templatetags/exercise_extras.py), les rappels
ajoutent : titres, tableaux, images du thème, formules KaTeX ($…$ et $$…$$) et blocs de code
exécutables par l'étudiant (```python exec).

Principe de sécurité : le Markdown passe par bleach (liste blanche de balises) ; les deux
éléments qui contournent le Markdown (formules et blocs exécutables) sont mis de côté avant
le rendu sous forme de simples jetons alphanumériques, puis remis APRÈS le nettoyage, toujours
échappés (django.utils.html.escape) : le texte de l'auteur ne peut donc jamais devenir du HTML.
"""
import re
import textwrap
import unicodedata

import bleach
import markdown as md
from django.conf import settings
from django.utils.html import escape
from django.utils.safestring import mark_safe

ALLOWED_TAGS = [
    "p", "br", "strong", "em", "del", "code", "pre", "hr",
    "ul", "ol", "li", "a", "blockquote",
    "h2", "h3", "h4",
    "table", "thead", "tbody", "tr", "th", "td",
    "img",
]


def _attribut_autorise(tag, name, value):
    """Liste blanche d'attributs. Pour <img>, seules les adresses du dossier des médias sont
    acceptées (les images des rappels, résolues plus bas) : pas d'image externe, qui
    permettrait de suivre les étudiants à la trace."""
    if tag == "a":
        return name in ("href", "title", "rel")
    if tag == "img":
        if name in ("alt", "title"):
            return True
        if name == "src":
            return value.startswith(settings.MEDIA_URL) and ".." not in value
        return False
    if tag == "code":
        return name == "class" and re.fullmatch(r"language-[\w+-]+", value) is not None
    return False


def _icone(contenu):
    return (
        '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false" '
        f'fill="currentColor">{contenu}</svg>'
    )


_ICONE_LECTURE = _icone('<path d="M4 2.5v11l9-5.5z"/>')
_ICONE_ARRET = _icone('<rect x="3.5" y="3.5" width="9" height="9" rx="1"/>')
_ICONE_RESET = _icone(  # flèche « retour » (Bootstrap Icons, licence MIT)
    '<path fill-rule="evenodd" d="M8 3a5 5 0 1 1-4.546 2.914.5.5 0 0 0-.908-.417A6 6 0 1 0 8 2z"/>'
    '<path d="M8 4.466V.534a.25.25 0 0 0-.41-.192L5.23 2.308a.25.25 0 0 0 0 .384l2.36 1.966A.25.25 0 0 0 8 4.466"/>'
)

# Bloc exécutable : ```python exec … ``` (la balise « exec » est le seul marqueur).
_BLOC_EXEC = re.compile(
    r"^```[ \t]*python[ \t]+exec[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL
)

# Ordre d'alternance important : les blocs et le code en ligne sont reconnus (et laissés
# intacts) AVANT les formules, pour qu'un « $ » dans du code ne soit pas pris pour une formule.
_FORMULE_OU_CODE = re.compile(
    r"(?P<bloc>```.*?```)"
    r"|(?P<ligne>`[^`\n]+`)"
    r"|(?P<centree>(?<!\\)\$\$.+?(?<!\\)\$\$)"
    r"|(?P<inline>(?<![\\$])\$(?=\S)[^$\n]*?(?<=\S)(?<!\\)\$(?!\d))",
    re.DOTALL,
)

_IMAGE_MARKDOWN = re.compile(r"(!\[[^\]]*\]\()([^)\s]+)(\))")


def _resoudre_images(texte, images):
    """Remplace ![légende](schema.png) par l'adresse réelle du fichier du thème ; un nom
    inconnu devient une mention visible plutôt qu'une image cassée silencieuse."""

    def remplacer(m):
        nom = m.group(2)
        if nom in images:
            return f"{m.group(1)}{images[nom]}{m.group(3)}"
        return f"*[image introuvable : {nom}]*"

    return _IMAGE_MARKDOWN.sub(remplacer, texte)


def _type_de_bloc(titre):
    """Type d'un sous-titre (### …) : « Syntaxe », « Exemple(s) », « Remarque(s) » (accents et
    majuscules ignorés) ; tout autre sous-titre reste un bloc « autre »."""
    t = unicodedata.normalize("NFD", re.sub(r"<[^>]+>", "", titre)).encode("ascii", "ignore").decode().lower().strip()
    for debut, type_ in (("syntaxe", "syntaxe"), ("exemple", "exemple"), ("remarque", "remarques")):
        if t.startswith(debut):
            return type_
    return "autre"


def _structurer(section):
    """Structure un cadre (<h2> + contenu) : le texte d'introduction (la notion) est regroupé, puis
    chaque sous-titre <h3> ouvre un bloc typé (syntaxe, exemple, remarques) mis en forme en CSS."""
    morceaux = re.split(r"(?=<h3>)", section)
    debut, blocs = morceaux[0], morceaux[1:]
    m = re.match(r"(<h2>.*?</h2>)(.*)", debut, re.DOTALL)
    if m and m.group(2).strip():
        debut = f'{m.group(1)}<div class="rappels-notion">{m.group(2)}</div>'
    sortie = [debut]
    for bloc in blocs:
        titre = re.match(r"<h3>(.*?)</h3>", bloc, re.DOTALL)
        type_ = _type_de_bloc(titre.group(1)) if titre else "autre"
        sortie.append(f'<div class="rappels-bloc rappels-bloc-{type_}">{bloc}</div>')
    return "".join(sortie)


def rendre_rappels(texte, images=None):
    """Convertit le Markdown des rappels en HTML sûr.

    texte  : contenu de Theme.rappels
    images : dictionnaire {nom de fichier: adresse} des images du thème
    """
    # Un formulaire HTML (le champ de l'admin) envoie les retours à la ligne en « \r\n » : sans
    # cette normalisation, les blocs ```python exec ne seraient pas reconnus (leur motif attend « \n »).
    texte = (texte or "").replace("\r\n", "\n").replace("\r", "\n")
    texte = textwrap.dedent(texte).strip()
    if not texte:
        return mark_safe("")

    mis_de_cote = {}

    def garder(html):
        jeton = f"ZZRAPPEL{len(mis_de_cote)}ZZ"
        mis_de_cote[jeton] = html
        return jeton

    # 1. Blocs de code exécutables → jeton seul sur sa ligne (devient un <p> après Markdown).
    def bloc_exec(m):
        code = m.group(1).rstrip("\n")
        html = (
            '<div class="rappel-exec">'
            '<div class="rappel-exec-editeur">'
            f'<textarea class="rappel-exec-code" spellcheck="false">{escape(code)}</textarea>'
            # Petites icônes dans le coin haut droit de l'éditeur : lecture, arrêt (à la place de
            # la lecture pendant l'exécution) et remise à zéro (seulement si le code est modifié).
            '<div class="rappel-exec-outils">'
            f'<button type="button" class="rappel-exec-reset" hidden title="Remettre le code d\'origine" '
            f'aria-label="Remettre le code d\'origine">{_ICONE_RESET}</button>'
            f'<button type="button" class="rappel-exec-run" disabled title="Chargement de Python…" '
            f'aria-label="Exécuter">{_ICONE_LECTURE}</button>'
            f'<button type="button" class="rappel-exec-stop" hidden title="Arrêter" '
            f'aria-label="Arrêter">{_ICONE_ARRET}</button>'
            "</div></div>"
            '<div class="sandbox-output rappel-exec-output" aria-live="polite" hidden></div>'
            "</div>"
        )
        return "\n\n" + garder(html) + "\n\n"

    texte = _BLOC_EXEC.sub(bloc_exec, texte)

    # 2. Formules : mises de côté telles quelles (KaTeX les rend côté navigateur).
    def formule(m):
        if m.group("centree") or m.group("inline"):
            return garder(escape(m.group(0)))
        return m.group(0)

    texte = _FORMULE_OU_CODE.sub(formule, texte)

    # 3. Images du thème, puis Markdown → HTML nettoyé.
    texte = _resoudre_images(texte, images or {})
    html = md.markdown(texte, extensions=["fenced_code", "tables"])
    html = bleach.clean(html, tags=ALLOWED_TAGS, attributes=_attribut_autorise, strip=True)
    # Une <img> dont l'adresse a été refusée (externe, etc.) ne montrerait qu'un cadre vide.
    html = re.sub(r"<img(?![^>]*\bsrc=)[^>]*>", "", html)

    # 4. Remise en place. Les blocs exécutables sortent de leur <p> (un <div> n'a rien à y faire).
    for jeton, contenu in mis_de_cote.items():
        html = html.replace(f"<p>{jeton}</p>", contenu).replace(jeton, contenu)

    # 5. Structure de chaque cadre, puis un cadre par titre : chaque <h2> ouvre une nouvelle section (cadre propre en CSS).
    # Un éventuel texte avant le premier titre forme son propre cadre.
    sections = [morceau for morceau in re.split(r"(?=<h2>)", html) if morceau.strip()]
    html = "".join(
        f'<section class="rappels-section">{_structurer(morceau)}</section>' for morceau in sections
    )
    return mark_safe(html)


def images_du_theme(theme):
    """{nom de fichier: adresse} pour les images du thème."""
    return {img.nom: img.fichier.url for img in theme.rappel_images.all()}


def rappels_html(theme):
    return rendre_rappels(theme.rappels, images_du_theme(theme))


def a_des_rappels(theme):
    return bool((theme.rappels or "").strip())
