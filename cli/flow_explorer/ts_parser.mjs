// Reads TypeScript and JavaScript files for tsindex.py, one JSON request per line.
// It only reports what each file declares and uses. Python works out what links to what.
import readline from "node:readline";
import ts from "typescript";

const SCRIPT_KINDS = {
  ".ts": ts.ScriptKind.TS,
  ".tsx": ts.ScriptKind.TSX,
  ".mts": ts.ScriptKind.TS,
  ".cts": ts.ScriptKind.TS,
  ".js": ts.ScriptKind.JSX,
  ".jsx": ts.ScriptKind.JSX,
  ".mjs": ts.ScriptKind.JS,
  ".cjs": ts.ScriptKind.JS,
};

const isFunctionLike = (node) =>
  ts.isArrowFunction(node) || ts.isFunctionExpression(node);

function unwrap(node) {
  let current = node;
  while (
    current &&
    (ts.isAsExpression(current) ||
      ts.isSatisfiesExpression(current) ||
      ts.isParenthesizedExpression(current) ||
      ts.isNonNullExpression(current) ||
      ts.isTypeAssertionExpression(current))
  ) {
    current = current.expression;
  }
  return current;
}

/** The function inside `fn`, `memo(fn)`, `forwardRef(fn)`, `useCallback(fn, [])`. */
function functionValue(initializer) {
  const value = unwrap(initializer);
  if (!value) return null;
  if (isFunctionLike(value)) return value;
  if (ts.isCallExpression(value)) {
    for (const argument of value.arguments) {
      const inner = functionValue(argument);
      if (inner) return inner;
    }
  }
  return null;
}

function chainOf(node) {
  const parts = [];
  let current = unwrap(node);
  while (current && ts.isPropertyAccessExpression(current)) {
    parts.unshift(current.name.text);
    current = unwrap(current.expression);
  }
  if (!current) return null;
  if (current.kind === ts.SyntaxKind.ThisKeyword) return ["this", ...parts];
  if (ts.isIdentifier(current)) return [current.text, ...parts];
  return null;
}

function bindingNames(name, into) {
  if (ts.isIdentifier(name)) {
    into.add(name.text);
    return;
  }
  for (const element of name.elements) {
    if (ts.isBindingElement(element)) bindingNames(element.name, into);
  }
}

function hasModifier(node, kind) {
  return ts.canHaveModifiers(node) && ts.getModifiers(node)?.some((m) => m.kind === kind);
}

function parseModule(path, text) {
  const extension = path.slice(path.lastIndexOf("."));
  const file = ts.createSourceFile(
    path,
    text,
    ts.ScriptTarget.Latest,
    true,
    SCRIPT_KINDS[extension] ?? ts.ScriptKind.TSX,
  );
  const lines = text.split("\n");
  const lineOf = (position) => file.getLineAndCharacterOfPosition(position).line + 1;

  const module = { symbols: [], imports: {}, exports: {}, stars: [] };
  const seen = new Set();
  // Filled while declaring, so a parent's walk can skip its nested symbols.
  const symbolNodes = new Set();

  function declare(qual, kind, rangeNode, bodyNode, extra = {}) {
    if (seen.has(qual)) return null;
    seen.add(qual);
    const symbol = {
      qual,
      kind,
      line: lineOf(rangeNode.getStart(file, false)),
      end_line: lineOf(rangeNode.getEnd()),
      children: [],
      uses: [],
      ...extra,
    };
    symbol.bodyNode = bodyNode;
    symbol.rangeNode = rangeNode;
    module.symbols.push(symbol);
    return symbol;
  }

  function declareNested(parent, node) {
    const visit = (child) => {
      if (ts.isTypeNode(child)) return;
      if (ts.isFunctionDeclaration(child) && child.name) {
        addFunction(`${parent.qual}.${child.name.text}`, child, child, parent);
        return;
      }
      if (ts.isVariableStatement(child)) {
        const declarations = child.declarationList.declarations;
        const single = declarations.length === 1;
        for (const declaration of declarations) {
          const inner = functionValue(declaration.initializer);
          if (inner && ts.isIdentifier(declaration.name)) {
            addFunction(
              `${parent.qual}.${declaration.name.text}`,
              single ? child : declaration,
              inner,
              parent,
            );
          } else {
            ts.forEachChild(declaration, visit);
          }
        }
        return;
      }
      if (ts.isClassDeclaration(child)) return;
      ts.forEachChild(child, visit);
    };
    ts.forEachChild(node, visit);
  }

  function addFunction(qual, rangeNode, bodyNode, parent, kind = "function") {
    const symbol = declare(qual, kind, rangeNode, bodyNode);
    if (!symbol) return;
    symbolNodes.add(rangeNode);
    if (parent) parent.children.push(symbol);
    declareNested(symbol, bodyNode);
  }

  function addClass(qual, node) {
    const heritage = (node.heritageClauses ?? []).find(
      (clause) => clause.token === ts.SyntaxKind.ExtendsKeyword,
    );
    const bases = (heritage?.types ?? []).map((type) => chainOf(type.expression)).filter(Boolean);
    const symbol = declare(qual, "class", node, node, { bases });
    if (!symbol) return;
    symbolNodes.add(node);
    for (const member of node.members) {
      const name = member.name && ts.isIdentifier(member.name) ? member.name.text : null;
      if (ts.isConstructorDeclaration(member)) {
        addFunction(`${qual}.constructor`, member, member, symbol, "method");
      } else if (
        name &&
        (ts.isMethodDeclaration(member) ||
          ts.isGetAccessorDeclaration(member) ||
          ts.isSetAccessorDeclaration(member))
      ) {
        addFunction(`${qual}.${name}`, member, member, symbol, "method");
      } else if (name && ts.isPropertyDeclaration(member) && functionValue(member.initializer)) {
        addFunction(`${qual}.${name}`, member, functionValue(member.initializer), symbol, "method");
      }
    }
  }

  function addObjectMethods(qual, object, owner) {
    for (const property of object.properties) {
      const name = property.name && ts.isIdentifier(property.name) ? property.name.text : null;
      if (!name) continue;
      if (ts.isMethodDeclaration(property)) {
        addFunction(`${qual}.${name}`, property, property, owner, "method");
      } else if (ts.isPropertyAssignment(property) && functionValue(property.initializer)) {
        addFunction(`${qual}.${name}`, property, functionValue(property.initializer), owner, "method");
      }
    }
  }

  function addVariable(declaration, rangeNode) {
    if (!ts.isIdentifier(declaration.name)) return;
    const name = declaration.name.text;
    const inner = functionValue(declaration.initializer);
    if (inner) {
      addFunction(name, rangeNode, unwrap(declaration.initializer) === inner ? inner : declaration.initializer);
      return;
    }
    const symbol = declare(name, "const", rangeNode, declaration.initializer ?? declaration);
    if (!symbol) return;
    symbolNodes.add(rangeNode);
    const value = unwrap(declaration.initializer);
    if (value && ts.isObjectLiteralExpression(value)) addObjectMethods(name, value, symbol);
  }

  for (const statement of file.statements) {
    if (ts.isImportDeclaration(statement)) {
      const clause = statement.importClause;
      if (!clause || clause.isTypeOnly) continue;
      const from = statement.moduleSpecifier.text;
      if (clause.name) module.imports[clause.name.text] = { module: from, name: "default" };
      const bindings = clause.namedBindings;
      if (bindings && ts.isNamespaceImport(bindings)) {
        module.imports[bindings.name.text] = { module: from, name: "*" };
      } else if (bindings) {
        for (const element of bindings.elements) {
          if (element.isTypeOnly) continue;
          module.imports[element.name.text] = {
            module: from,
            name: (element.propertyName ?? element.name).text,
          };
        }
      }
    } else if (ts.isExportDeclaration(statement)) {
      if (statement.isTypeOnly) continue;
      const from = statement.moduleSpecifier?.text;
      const clause = statement.exportClause;
      if (!clause && from) {
        module.stars.push(from);
      } else if (clause && ts.isNamespaceExport(clause) && from) {
        module.exports[clause.name.text] = { module: from, name: "*" };
      } else if (clause) {
        for (const element of clause.elements) {
          if (element.isTypeOnly) continue;
          const source = (element.propertyName ?? element.name).text;
          module.exports[element.name.text] = from
            ? { module: from, name: source }
            : { local: source };
        }
      }
    } else if (ts.isExportAssignment(statement)) {
      const value = unwrap(statement.expression);
      if (ts.isIdentifier(value)) {
        module.exports.default = { local: value.text };
      } else {
        addFunction("default", statement, statement.expression);
        module.exports.default = { local: "default" };
      }
    } else if (ts.isFunctionDeclaration(statement)) {
      const name = statement.name?.text ?? "default";
      addFunction(name, statement, statement);
      if (hasModifier(statement, ts.SyntaxKind.DefaultKeyword)) {
        module.exports.default = { local: name };
      }
    } else if (ts.isClassDeclaration(statement)) {
      const name = statement.name?.text ?? "default";
      addClass(name, statement);
      if (hasModifier(statement, ts.SyntaxKind.DefaultKeyword)) {
        module.exports.default = { local: name };
      }
    } else if (ts.isVariableStatement(statement)) {
      const declarations = statement.declarationList.declarations;
      for (const declaration of declarations) {
        addVariable(declaration, declarations.length === 1 ? statement : declaration);
      }
    }
  }

  // What each symbol uses, leaving out its nested symbols' code and its own locals.
  for (const symbol of module.symbols) {
    const skip = new Set(symbol.children.map((child) => child.rangeNode));
    const locals = new Set();
    const uses = new Map();
    const add = (chain, kind, node) => {
      if (!chain || (chain[0] !== "this" && locals.has(chain[0]))) return;
      const key = `${chain.join(".")}|${kind}`;
      if (!uses.has(key)) uses.set(key, { chain, kind, line: lineOf(node.getStart(file)) });
    };
    const collectLocals = (node) => {
      if (ts.isTypeNode(node) || skip.has(node)) return;
      if (ts.isVariableDeclaration(node) || ts.isParameter(node) || ts.isBindingElement(node)) {
        bindingNames(node.name, locals);
      } else if (ts.isCatchClause(node) && node.variableDeclaration) {
        bindingNames(node.variableDeclaration.name, locals);
      }
      ts.forEachChild(node, collectLocals);
    };
    const isReadPosition = (node) => {
      const parent = node.parent;
      if (ts.isPropertyAccessExpression(parent)) return parent.expression === node;
      if (ts.isPropertyAssignment(parent)) return parent.initializer === node;
      if (
        ts.isVariableDeclaration(parent) ||
        ts.isParameter(parent) ||
        ts.isBindingElement(parent) ||
        ts.isJsxAttribute(parent) ||
        ts.isFunctionDeclaration(parent) ||
        ts.isMethodDeclaration(parent) ||
        ts.isLabeledStatement(parent) ||
        ts.isBreakOrContinueStatement(parent)
      ) {
        return false;
      }
      return true;
    };
    const visit = (node) => {
      if (ts.isTypeNode(node) || skip.has(node)) return;
      if (ts.isCallExpression(node)) {
        if (node.expression.kind === ts.SyntaxKind.ImportKeyword) {
          const target = node.arguments[0];
          if (target && ts.isStringLiteralLike(target)) {
            const key = `import|${target.text}`;
            if (!uses.has(key)) {
              uses.set(key, { import: target.text, kind: "call", line: lineOf(node.getStart(file)) });
            }
          }
          return;
        }
        add(chainOf(node.expression), "call", node);
        const callee = unwrap(node.expression);
        if (!chainOf(callee)) visit(node.expression);
        for (const argument of node.arguments) {
          if (chainOf(argument)) add(chainOf(argument), "ref", argument);
          else visit(argument);
        }
        return;
      }
      if (ts.isNewExpression(node)) {
        add(chainOf(node.expression), "call", node);
        for (const argument of node.arguments ?? []) visit(argument);
        return;
      }
      if (ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) {
        const chain = chainOf(node.tagName);
        if (chain && (chain.length > 1 || /^[A-Z]/.test(chain[0]))) add(chain, "call", node);
        ts.forEachChild(node.attributes, visit);
        return;
      }
      if (ts.isJsxClosingElement(node)) return;
      if (ts.isJsxExpression(node) && node.parent && ts.isJsxAttribute(node.parent)) {
        if (node.expression && chainOf(node.expression)) {
          add(chainOf(node.expression), "ref", node.expression);
          return;
        }
      }
      if (ts.isIdentifier(node)) {
        if (isReadPosition(node)) add([node.text], "read", node);
        return;
      }
      ts.forEachChild(node, visit);
    };
    if (symbol.kind !== "class") {
      collectLocals(symbol.bodyNode);
      visit(symbol.bodyNode);
    }
    symbol.uses = [...uses.values()].sort((a, b) => a.line - b.line);
  }

  // A symbol's own text, with nested symbols reduced to one line each.
  for (const symbol of module.symbols) {
    const own = [];
    const nested = symbol.children
      .map((child) => ({ line: child.line, end_line: child.end_line, qual: child.qual }))
      .sort((a, b) => a.line - b.line);
    let at = symbol.line;
    for (const child of nested) {
      if (child.line < at) continue;
      own.push(...lines.slice(at - 1, child.line - 1));
      const first = lines[child.line - 1] ?? "";
      const indent = first.slice(0, first.length - first.trimStart().length);
      own.push(`${indent}${child.qual.split(".").pop()}: ...`);
      at = child.end_line + 1;
    }
    own.push(...lines.slice(at - 1, symbol.end_line));
    symbol.source = own.join("\n");
    delete symbol.bodyNode;
    delete symbol.rangeNode;
    delete symbol.children;
  }
  return module;
}

const input = readline.createInterface({ input: process.stdin });
input.on("line", (line) => {
  let reply;
  try {
    const { path, text } = JSON.parse(line);
    reply = parseModule(path, text);
  } catch (error) {
    reply = { error: String(error) };
  }
  process.stdout.write(`${JSON.stringify(reply)}\n`);
});
