from django.contrib import admin
from django.urls import path, include, re_path
from accounts.views import (
    IdentifiantLoginView,
    ChangerMotDePasseView,
    ReinitialiserMotDePasseView,
    demande_mot_de_passe_oublie,
    mot_de_passe_oublie_envoye,
    demandes_reinitialisation,
    importer_eleves_view,
)
from django.contrib.auth.views import LogoutView
from django.http import HttpResponsePermanentRedirect
from django.templatetags.static import static
from exercises import views as ex_views
from . import pwa
from anki_review import views_notifications


def _redirect_static(nom_fichier):
    """Redirige une URL racine (/favicon.ico...) vers le fichier dans /static/.

    Les navigateurs et iOS réclament ces fichiers à la racine, sans tenir compte
    des balises <link> du <head> : sans cette redirection, chaque demande finit en
    404 et pollue django.log.
    """
    def vue(request):
        return HttpResponsePermanentRedirect(static(nom_fichier))
    return vue


urlpatterns = [
    path('favicon.ico', _redirect_static('favicon.ico')),
    path('apple-touch-icon.png', _redirect_static('apple-touch-icon.png')),
    path('apple-touch-icon-precomposed.png', _redirect_static('apple-touch-icon.png')),
    path('sw.js', pwa.service_worker, name='pwa_sw'),
    path('anki/sw.js', pwa.service_worker, name='pwa_sw_anki'),
    path('manifest.webmanifest', pwa.manifeste_codexo, name='pwa_manifest'),
    path('anki.webmanifest', pwa.manifeste_anki, name='pwa_manifest_anki'),
    path('admin/', admin.site.urls),
    path('login/', IdentifiantLoginView.as_view(), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('changer-mot-de-passe/', ChangerMotDePasseView.as_view(), name='changer_mot_de_passe'),
    path('reinitialiser/<uidb64>/<token>/', ReinitialiserMotDePasseView.as_view(), name='reinitialiser_mot_de_passe'),
    path('mot-de-passe-oublie/', demande_mot_de_passe_oublie, name='mot_de_passe_oublie'),
    path('mot-de-passe-oublie/envoye/', mot_de_passe_oublie_envoye, name='mot_de_passe_oublie_envoye'),
    path('demandes-reinitialisation/', demandes_reinitialisation, name='demandes_reinitialisation'),
    path('importer-eleves/', importer_eleves_view, name='importer_eleves'),
    path('', ex_views.theme_list, name='theme_list'),
    path('guide/', ex_views.guide, name='guide'),
    path('nouveau/pas-a-pas/', ex_views.intro_pas_a_pas, name='intro_pas_a_pas'),
    path('bac-a-sable/', ex_views.sandbox, name='sandbox'),
    path('mes-demandes-aide/', ex_views.mes_demandes_aide, name='mes_demandes_aide'),
    path('demandes-aide/', ex_views.demandes_aide, name='demandes_aide'),
    path('demandes-aide/<int:demande_id>/', ex_views.demande_aide_detail, name='demande_aide_detail'),
    path('notifications/', views_notifications.page_codexo, name='notifications_codexo'),
    path('notifications/preferences/', views_notifications.enregistrer_preferences_codexo, name='notifications_codexo_preferences'),
    path('stats/', ex_views.stats, name='stats'),
    path('stats/visibilite/', ex_views.classe_visibility, name='classe_visibility'),
    path('trafic/', ex_views.trafic, name='trafic'),
    path('journal/', ex_views.journal, name='journal'),
    path('theme/<slug:theme_slug>/', ex_views.exercise_list, name='exercise_list'),
    path('theme/<slug:theme_slug>/rappels/', ex_views.rappels, name='rappels'),
    path('api/theme/<slug:theme_slug>/rappels/lecture/', ex_views.rappels_lecture, name='rappels_lecture'),
    path('theme/<slug:theme_slug>/<slug:exercise_slug>/', ex_views.exercise_detail, name='exercise_detail'),
    path('theme/<slug:theme_slug>/<slug:exercise_slug>/pas-a-pas/', ex_views.exercise_stepper, name='exercise_stepper'),
    path('api/exercise/<int:exercise_id>/tests/', ex_views.exercise_tests, name='exercise_tests'),
    path('api/exercise/<int:exercise_id>/submit/', ex_views.submit_result, name='submit_result'),
    path('api/exercise/<int:exercise_id>/abandon/', ex_views.abandon_exercise, name='abandon_exercise'),
    path('api/exercise/<int:exercise_id>/pas-a-pas/', ex_views.stepper_usage, name='stepper_usage'),
    path('api/exercise/<int:exercise_id>/demander-aide/', ex_views.demander_aide, name='demander_aide'),
    path('api/hint/<int:hint_id>/viewed/', ex_views.hint_viewed, name='hint_viewed'),
    path("anki/", include("anki_review.urls")),
]
# Suppression de /signup/ (06/09/2026) : plus d'inscription publique, pour aucun
# rôle. Voir contexte-technique.md — comptes créés uniquement via /admin/ (profs) ou
# la commande "importer_eleves" (élèves).

# Fichiers envoyés par les utilisateurs (images des cartes anki_review) : servis par
# Django lui-même, en local COMME en production. Sur le VPS, on n'a pas la main sur la
# configuration d'Apache (pas d'Alias /media/ possible), et le helper static() de
# Django ne fonctionne qu'avec DEBUG=True. Moins performant qu'un Alias Apache, mais
# largement suffisant pour le trafic d'une classe. Réservé aux utilisateurs connectés :
# les images des cartes ne sont pas accessibles publiquement.
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.views.static import serve

urlpatterns += [
    re_path(
        r'^%s(?P<path>.*)$' % settings.MEDIA_URL.lstrip('/'),
        login_required(serve),
        {'document_root': settings.MEDIA_ROOT},
    ),
]
