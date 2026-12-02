#!/usr/bin/env node
// List (or rewrite) reads of a component-level variable from inside nested
// functions of that component.
//
// Why: V8 allocates one context object per function activation for every
// variable that ANY nested closure references.  useCallback / useMemo keep
// closures from older renders alive, each of those keeps its render's
// context, and that context holds the variable's value at that render.  A
// large value (the conversation list) read by one nested function is thus
// pinned once per retained render.  Reading it through a ref keeps the value
// out of the context.
//
// Usage:
//   node scripts/mem_probe/render_scope_refs.js <file.tsx> <Component> <var> [--rewrite <refExpr> --out <path>]
//
// Resolution is by symbol, so a parameter or local that shadows the name is
// not reported.
const path = require('path');
const fs = require('fs');
const ts = require(path.join(__dirname, '..', '..', 'frontend', 'node_modules', 'typescript'));

function analyse(file, componentName, varName) {
  const program = ts.createProgram({
    rootNames: [file],
    options: { noResolve: true, noLib: true, jsx: ts.JsxEmit.Preserve, target: ts.ScriptTarget.ESNext, allowJs: false },
  });
  const sf = program.getSourceFile(file);
  const checker = program.getTypeChecker();
  const isFn = (n) => ts.isArrowFunction(n) || ts.isFunctionExpression(n) || ts.isFunctionDeclaration(n) || ts.isMethodDeclaration(n);

  // The component: a function declaration or a variable whose initialiser
  // contains the function (possibly wrapped: React.memo(() => ...)).
  let component = null;
  const findComponent = (n) => {
    if (component) return;
    if (ts.isFunctionDeclaration(n) && n.name && n.name.text === componentName) { component = n; return; }
    if (ts.isVariableDeclaration(n) && ts.isIdentifier(n.name) && n.name.text === componentName && n.initializer) {
      const dig = (m) => { if (component) return; if (isFn(m)) { component = m; return; } ts.forEachChild(m, dig); };
      dig(n.initializer);
      return;
    }
    ts.forEachChild(n, findComponent);
  };
  findComponent(sf);
  if (!component) throw new Error(`component ${componentName} not found in ${file}`);

  // The binding: declared directly in the component body (not in a nested fn).
  let symbol = null;
  const findBinding = (n) => {
    if (symbol) return;
    if (n !== component && isFn(n)) return;
    if ((ts.isBindingElement(n) || ts.isVariableDeclaration(n)) && ts.isIdentifier(n.name) && n.name.text === varName) {
      symbol = checker.getSymbolAtLocation(n.name);
      return;
    }
    ts.forEachChild(n, findBinding);
  };
  findBinding(component.body);
  if (!symbol) throw new Error(`${varName} is not declared directly in ${componentName}`);

  const hits = [];
  const walk = (n, depth) => {
    const d = n !== component && isFn(n) ? depth + 1 : depth;
    if (ts.isIdentifier(n) && n.text === varName && d > 0) {
      const p = n.parent;
      const isPropName = (ts.isPropertyAccessExpression(p) && p.name === n)
        || (ts.isPropertyAssignment(p) && p.name === n)
        || (ts.isJsxAttribute(p) && p.name === n);
      if (!isPropName) {
        const shorthand = ts.isShorthandPropertyAssignment(p) && p.name === n;
        const sym = shorthand ? checker.getShorthandAssignmentValueSymbol(p) : checker.getSymbolAtLocation(n);
        if (sym === symbol) {
          const { line } = sf.getLineAndCharacterOfPosition(n.getStart(sf));
          hits.push({ line: line + 1, start: n.getStart(sf), end: n.getEnd(), shorthand });
        }
      }
    }
    ts.forEachChild(n, (c) => walk(c, d));
  };
  walk(component.body, 0);
  return { hits, text: sf.text };
}

module.exports = { analyse };

if (require.main === module) {
  const [file, comp, v, ...rest] = process.argv.slice(2);
  const opt = (k) => { const i = rest.indexOf(k); return i >= 0 ? rest[i + 1] : null; };
  const { hits, text } = analyse(path.resolve(file), comp, v);
  const refExpr = opt('--rewrite');
  if (refExpr) {
    let out = text;
    for (const h of [...hits].sort((a, b) => b.start - a.start)) {
      out = out.slice(0, h.start) + (h.shorthand ? `${v}: ${refExpr}` : refExpr) + out.slice(h.end);
    }
    fs.writeFileSync(opt('--out'), out);
    console.log(`rewrote ${hits.length} reads -> ${opt('--out')}`);
  } else {
    const lines = text.split('\n');
    for (const h of hits) console.log(`${h.line}${h.shorthand ? ' (shorthand)' : ''}: ${lines[h.line - 1].trim().slice(0, 150)}`);
    console.log(`${hits.length} nested reads of ${v} in ${comp}`);
  }
}
