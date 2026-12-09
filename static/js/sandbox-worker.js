// Worker du bac à sable : Pyodide tourne ici, hors de la page, pour que le bouton « Arrêter »
// puisse interrompre un programme qui ne se termine pas (boucle infinie) : la page appelle
// worker.terminate(), ce qui coupe net l'exécution, puis relance un worker tout neuf.
// Une exécution dans la page elle-même (thread principal) ne peut pas être interrompue.
//
// Messages envoyés à la page :
//   {type: "ready"}                  Python est chargé, on peut exécuter
//   {type: "stdout", text}           texte écrit avec print() (envoyé au fil de l'eau)
//   {type: "done", error}            fin de l'exécution (error = texte de l'erreur, ou null)
//   {type: "fatal", message}         Python n'a pas pu être chargé
// Message reçu de la page :
//   {type: "run", code}              exécuter ce code

importScripts("https://cdn.jsdelivr.net/pyodide/v0.28.3/full/pyodide.js");

let pyodide = null;

// Exécution dans un espace de noms frais à chaque fois (comme pour les exercices, voir
// __EXEC_NS__ dans exercise.js) : une variable définie lors d'une exécution précédente ne
// reste pas disponible par erreur. Les print() sont envoyés à la page par setStdout (voir
// plus bas) ; seule l'erreur éventuelle est renvoyée ici, sous une forme SIMPLIFIÉE (pas de
// « Traceback », pas de « File "<code>" ») :
//     Erreur à la ligne 6 :
//         print(resultat)
//     NameError: name 'resultat' is not defined
// On ne garde que la dernière ligne de l'étudiant (celle où l'erreur se produit, et le nom de la
// fonction si elle est dedans) : une récursion infinie ne produit plus des centaines de lignes.
const RUNNER = `
import sys, traceback

__sb_error__ = None
__sb_ns__ = {"__name__": "__main__"}

def __sb_ligne__(n):
    lignes = __SB_CODE__.splitlines()
    return lignes[n - 1].strip() if n and 0 < n <= len(lignes) else ""

try:
    exec(compile(__SB_CODE__, "<code>", "exec"), __sb_ns__)
except SyntaxError as _e:
    _texte = (_e.text or "").strip() or __sb_ligne__(_e.lineno)
    _debut = "Erreur à la ligne %d :" % _e.lineno if _e.lineno else "Erreur :"
    __sb_error__ = _debut + ("\\n    " + _texte if _texte else "") + "\\n%s: %s" % (type(_e).__name__, _e.msg)
except BaseException as _e:
    _msg = "".join(traceback.format_exception_only(type(_e), _e)).strip()
    _etapes = [f for f in traceback.extract_tb(_e.__traceback__) if f.filename == "<code>"]
    if _etapes:
        _f = _etapes[-1]
        _ou = "" if _f.name == "<module>" else " (dans la fonction %s)" % _f.name
        __sb_error__ = "Erreur à la ligne %d%s :\\n    %s\\n%s" % (_f.lineno, _ou, __sb_ligne__(_f.lineno), _msg)
    else:
        __sb_error__ = _msg
finally:
    sys.stdout.flush()
`;

async function init() {
  try {
    pyodide = await loadPyodide();
    // Texte brut envoyé au fil de l'eau (et non ligne par ligne, mode « batched ») : sinon un
    // print("...", end="") sans retour à la ligne resterait en attente et n'apparaîtrait pas.
    const decoder = new TextDecoder();
    pyodide.setStdout({
      write: function (buf) {
        postMessage({ type: "stdout", text: decoder.decode(buf, { stream: true }) });
        return buf.length;
      },
    });
    postMessage({ type: "ready" });
  } catch (e) {
    postMessage({ type: "fatal", message: String(e) });
  }
}

onmessage = async function (ev) {
  if (!pyodide || !ev.data || ev.data.type !== "run") return;
  const code = ev.data.code;
  try {
    if (/\bnumpy\b/.test(code)) {
      // Callbacks vides : par défaut, les messages de chargement (« Loading numpy »…)
      // passent par setStdout et apparaîtraient dans l'affichage de l'étudiant.
      await pyodide.loadPackage("numpy", {
        messageCallback: function () {},
        errorCallback: function () {},
      });
    }
    pyodide.globals.set("__SB_CODE__", code);
    await pyodide.runPythonAsync(RUNNER);
    const error = pyodide.globals.get("__sb_error__");
    postMessage({ type: "done", error: error || null });
  } catch (e) {
    postMessage({ type: "done", error: "Erreur inattendue : " + e.message });
  }
};

init();
