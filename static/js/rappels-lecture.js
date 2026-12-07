// Suivi de la lecture des « Rappels » : part du cours passée à l'écran (entre 0 et 1).
//
// On retient le point le plus bas atteint dans le cours (bas de l'écran) en faisant défiler la
// page, rapporté à la hauteur du cours. C'est ce qui est passé à l'écran, pas ce qui a été
// lu. L'envoi se fait une fois, quand on quitte la page ou qu'elle passe en arrière-plan
// (même principe que le pas à pas, static/js/stepper.js) ; le serveur garde le maximum de la
// journée pour ce thème. Rien n'est envoyé tant que rien n'a progressé depuis le dernier envoi.
(function () {
  const script = document.currentScript;
  const url = script && script.dataset.url;
  const zone = document.querySelector(".rappels");
  if (!url || !zone || !navigator.sendBeacon) return;

  let pointBas = 0;      // px depuis le haut du cours, jusqu'où le bas de l'écran est allé
  let dernierEnvoi = 0;  // progression déjà envoyée

  function mesurer() {
    const r = zone.getBoundingClientRect();
    if (r.height <= 0) return;
    pointBas = Math.max(pointBas, Math.min(window.innerHeight - r.top, r.height));
  }

  function progression() {
    const r = zone.getBoundingClientRect();
    if (r.height <= 0) return 0;
    const p = pointBas / r.height;
    return Math.round(Math.min(p >= 0.995 ? 1 : p, 1) * 1000) / 1000;
  }

  function getCookie(name) {
    const match = document.cookie.match(new RegExp("(^|;\\s*)" + name + "=([^;]*)"));
    return match ? decodeURIComponent(match[2]) : "";
  }

  function envoyer() {
    mesurer();
    const p = progression();
    if (p <= dernierEnvoi) return;
    const payload = new URLSearchParams();
    payload.set("progression", String(p));
    payload.set("csrfmiddlewaretoken", getCookie("csrftoken"));
    if (navigator.sendBeacon(url, payload)) dernierEnvoi = p;
  }

  window.addEventListener("scroll", mesurer, { passive: true });
  window.addEventListener("resize", mesurer);
  window.addEventListener("load", mesurer);
  window.addEventListener("pagehide", envoyer);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") envoyer();
  });
  mesurer();
})();
