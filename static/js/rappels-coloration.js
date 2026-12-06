// Coloration syntaxique des blocs de code NON exécutables des « Rappels » (```python et ```sql).
//
// On réutilise CodeMirror en lecture seule (addon « runmode ») : il découpe le texte en
// éléments <span class="cm-…"> sans créer d'éditeur, avec les mêmes couleurs que les blocs
// exécutables (voir style.css). Les blocs exécutables ne sont pas concernés (ce ne sont pas des
// <pre><code class="language-…">, ils sont gérés par rappels.js). Sans CodeMirror (CDN
// injoignable), le code reste affiché en texte brut.
(function () {
  if (typeof CodeMirror === "undefined" || typeof CodeMirror.runMode !== "function") return;

  // Langage du bloc → mode CodeMirror.
  const MODES = { python: "python", sql: "text/x-sql" };

  document.querySelectorAll(".rappels pre > code").forEach(function (code) {
    const m = /(?:^|\s)language-([\w+-]+)/.exec(code.className);
    if (!m || !MODES[m[1]]) return;
    const texte = code.textContent.replace(/\n$/, "");
    code.textContent = "";
    CodeMirror.runMode(texte, MODES[m[1]], code);
    code.classList.add("cm-s-default");
    code.parentNode.classList.add("rappel-colore");
  });
})();
