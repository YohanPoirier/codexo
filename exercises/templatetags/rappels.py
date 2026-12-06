from django import template

from exercises.rappels import a_des_rappels, rappels_html

register = template.Library()


@register.simple_tag
def rappels_du_theme(theme):
    """HTML (déjà nettoyé) des rappels de cours du thème : {% rappels_du_theme theme %}."""
    return rappels_html(theme)


@register.filter
def has_rappels(theme):
    """True si le thème a des rappels de cours à afficher : {% if theme|has_rappels %}."""
    return a_des_rappels(theme)
