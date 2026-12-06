// Blocs de code exécutables des « Rappels » d'un thème (```python exec dans le Markdown).
//
// Chaque bloc devient un éditeur modifiable (CodeMirror) avec trois petites icônes dans le coin
// haut droit : exécuter, arrêter et réinitialiser (retour au code d'origine). Les modifications ne sont pas conservées. Le moteur est le même que celui du bac à sable (sandbox-worker.js :
// Pyodide dans un worker, donc interruptible). Il n'y a qu'UN worker pour toute la page,
// partagé par les blocs : un seul bloc s'exécute à la fois, et chaque exécution repart d'un
// espace de noms vide (rien n'est partagé d'un bloc à l'autre, voir sandbox-worker.js).
// Rien n'est envoyé au serveur.
(function () {
  const blocs = Array.prototype.slice.call(document.querySelectorAll(".rappel-exec"));
  if (blocs.length === 0) return;

  // Même garde-fou que le bac à sable : un programme qui affiche sans fin ne doit pas faire
  // exploser la page.
  const MAX_PRINT_CHARS = 200000;

  let worker = null;
  let ready = false;
  let actif = null; // état du bloc en cours d'exécution (ou null)

  function escapeHtml(str) {
    return str.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function insertTabAtCursor(cm) {
    if (cm.somethingSelected()) cm.execCommand("indentMore");
    else cm.replaceSelection("    ", "end");
  }

  // --- Un état par bloc ---
  const etats = blocs.map(function (el) {
    const textarea = el.querySelector(".rappel-exec-code");
    const etat = {
      el: el,
      textarea: textarea,
      initial: textarea.value,
      cm: null,
      runBtn: el.querySelector(".rappel-exec-run"),
      stopBtn: el.querySelector(".rappel-exec-stop"),
      resetBtn: el.querySelector(".rappel-exec-reset"),
      output: el.querySelector(".rappel-exec-output"),
      printed: "",
      truncated: false,
      timer: null,
    };
    if (typeof CodeMirror !== "undefined") {
      etat.cm = CodeMirror.fromTextArea(textarea, {
        mode: "python",
        lineNumbers: true,
        indentUnit: 4,
        tabSize: 4,
        indentWithTabs: false,
        viewportMargin: Infinity,
        lineWrapping: true,
        extraKeys: {
          Tab: insertTabAtCursor,
          "Shift-Tab": "indentLess",
          "Ctrl-Enter": function () { lancer(etat); },
        },
      });
    }
    // « Réinitialiser » n'apparaît que si le code a été modifié.
    const majReset = function () { etat.resetBtn.hidden = code(etat) === etat.initial; };
    if (etat.cm) etat.cm.on("change", majReset);
    else textarea.addEventListener("input", majReset);
    return etat;
  });

  function code(etat) {
    return etat.cm ? etat.cm.getValue() : etat.textarea.value;
  }

  // --- Affichage du résultat (mêmes blocs que le bac à sable) ---
  function bloc(kind, text) {
    return '<div class="sandbox-block sandbox-' + kind + '"><pre>' + escapeHtml(text) + "</pre></div>";
  }

  function afficher(etat, enCours, erreur, notice) {
    etat.output.hidden = false; // le cadre de résultat n'apparaît qu'après la première exécution
    let html = "";
    if (etat.printed) {
      let t = etat.printed.replace(/\n$/, "");
      if (etat.truncated) t += "\n… (affichage tronqué)";
      html += bloc("print", t);
    }
    if (erreur) html += bloc("error", erreur.replace(/\n$/, ""));
    if (notice) html += bloc("notice", notice);
    if (!html) {
      html = enCours
        ? '<p class="sandbox-placeholder">Exécution en cours…</p>'
        : '<p class="sandbox-placeholder">Le code s\'est exécuté sans rien afficher.</p>';
    }
    etat.output.innerHTML = html;
  }

  function boutonsPrets() {
    etats.forEach(function (e) {
      e.runBtn.disabled = !ready || actif !== null;
      e.runBtn.title = !ready ? "Chargement de Python…" : "Exécuter (Ctrl+Entrée)";
      e.runBtn.hidden = actif === e; // pendant l'exécution, l'icône d'arrêt prend sa place
      e.stopBtn.hidden = actif !== e;
    });
  }

  // Python n'a pas pu être chargé : on le dit dans la zone de résultat de chaque exemple.
  function erreurChargement() {
    etats.forEach(function (e) {
      e.runBtn.title = "Erreur de chargement de Python";
      afficher(e, false, "Erreur de chargement de Python (réseau ?). Recharge la page pour réessayer.", null);
    });
  }

  // --- Worker partagé ---
  function demarrerWorker() {
    ready = false;
    boutonsPrets();
    const w = new Worker(RAPPELS_WORKER_URL);
    worker = w;

    w.onmessage = function (ev) {
      if (w !== worker) return; // message d'un worker déjà arrêté
      const msg = ev.data;
      if (msg.type === "ready") {
        ready = true;
        boutonsPrets();
      } else if (msg.type === "stdout") {
        if (!actif || actif.truncated) return;
        actif.printed += msg.text;
        if (actif.printed.length > MAX_PRINT_CHARS) {
          actif.printed = actif.printed.slice(0, MAX_PRINT_CHARS);
          actif.truncated = true;
        }
        planifierAffichage(actif);
      } else if (msg.type === "done") {
        if (!actif) return;
        const fini = actif;
        actif = null;
        boutonsPrets();
        afficher(fini, false, msg.error, null);
      } else if (msg.type === "fatal") {
        erreurChargement();
      }
    };

    w.onerror = function () {
      if (w !== worker) return;
      if (!ready) {
        erreurChargement();
        return;
      }
      const fini = actif;
      actif = null;
      if (fini) afficher(fini, false, "Erreur inattendue du moteur Python.", null);
      demarrerWorker();
    };
  }

  // Regroupe les mises à jour (100 ms au plus) quand un programme affiche très vite.
  function planifierAffichage(etat) {
    if (etat.timer) return;
    etat.timer = setTimeout(function () {
      etat.timer = null;
      if (actif === etat) afficher(etat, true, null, null);
    }, 100);
  }

  function lancer(etat) {
    if (!ready || actif) return;
    actif = etat;
    etat.printed = "";
    etat.truncated = false;
    boutonsPrets();
    afficher(etat, true, null, null);
    worker.postMessage({ type: "run", code: code(etat) });
  }

  // « Arrêter » : on supprime le worker (coupe net une boucle infinie) et on en relance un neuf.
  function arreter(etat) {
    if (actif !== etat) return;
    const ancien = worker;
    worker = null;
    ancien.terminate();
    actif = null;
    afficher(etat, false, null, "Exécution interrompue.");
    demarrerWorker();
  }

  etats.forEach(function (etat) {
    // Même délai que « Vérifier » dans les exercices : laisse au clavier virtuel mobile le temps
    // de transmettre la dernière frappe à l'éditeur avant de lire le code.
    etat.runBtn.addEventListener("click", function () { setTimeout(function () { lancer(etat); }, 150); });
    etat.stopBtn.addEventListener("click", function () { arreter(etat); });
    etat.resetBtn.addEventListener("click", function () {
      if (actif === etat) return;
      if (code(etat) !== etat.initial && !window.confirm("Remettre le code d'origine ? Tes modifications seront perdues.")) return;
      if (etat.cm) etat.cm.setValue(etat.initial);
      else etat.textarea.value = etat.initial;
    });
  });

  demarrerWorker();
})();
