/**
 * The scan behind `writeEnds.test.ts`: every place in a set of files that words
 * the failure of a write without the one judgment of what the failure says, and
 * every write that is sent with no limit.
 *
 * It asks the type checker, not the text.
 *
 * A WRITE is a `mutate` or `mutateAsync` of a TanStack mutation; a `post`, `put`,
 * `patch`, or `delete` of an axios client, but of the routes in `READS_BY_POST`; a call of a function under `src/` that
 * holds one of these, however deep; and a call of a function the scan cannot follow
 * that answers a promise (a prop, a parameter), since a dialog is often handed its
 * send.
 *
 * A HANDLER is what runs when a write fails: the `catch` of a `try` that holds a
 * write, the callback of a `.catch(` on one or the second of its `.then(`, an
 * `onError` of `useMutation` or of `mutate`, and an expression that shows a
 * mutation's `error` or `isError`.
 *
 * A handler is reported when it WORDS the failure (it, or a function under `src/`
 * it calls, holds a string of two words or more, a constant's value included; what
 * goes to `console` does not count) and never JUDGES it (neither it, nor a function
 * under `src/` that it hands the error to, names one of `JUDGES`). It is reported too
 * when the text it gives the owner for a lost answer says "fail".
 */
import * as ts from "typescript";

/** The functions that say whether a failure is a refusal, all in one module. */
export const OWNER = "/src/lib/removalOutcome.ts";
export const JUDGES: ReadonlySet<string> = new Set(["REFUSES_WITH_4XX_OR_503", "REFUSES_WITH_4XX_ONLY"]);
/** The owner's functions that take the text for a lost answer, as their second argument. */
const TAKES_LOST_TEXT: ReadonlySet<string> = new Set(["writeFailureText", "toastWriteFailure"]);

/** The routes a `post` only reads: their body is too long for a query. Each still has a limit. */
export const READS_BY_POST: readonly string[] = [
  "/inventory/devices/batch",
  "/cabling/pathfind/batch",
  "/reservations/availability",
  "/validate",
];
const isReadByPost = (call: ts.CallExpression) => {
  const path = call.arguments[0]?.getText().slice(1, -1) ?? "";
  return READS_BY_POST.some((read) => path.endsWith(read));
};

const CLIENT_WRITES: ReadonlySet<string> = new Set(["post", "put", "patch", "delete"]);
/** Members of an axios client that send past the limit `boundWrites` puts on the four above. */
const PAST_THE_LIMIT: ReadonlySet<string> = new Set(["postForm", "putForm", "patchForm", "request", "create"]);

export interface WriteEnd {
  /** The file, from the root the scan was given. */
  file: string;
  line: number;
  /** The function the place stands in, and what it is there. */
  place: string;
  problem: "one sentence for every cause" | "a lost answer called failed" | "no limit";
}

export interface ScanOptions {
  /** Clients whose writes carry a limit by themselves: `<file>#<name>`. */
  boundedClients: readonly string[];
  /** The longest limit a write may name. */
  longestMs: number;
}

type FunctionNode = ts.FunctionLikeDeclaration;

export function writeEnds(
  program: ts.Program,
  root: string,
  files: readonly string[],
  { boundedClients, longestMs }: ScanOptions,
): WriteEnd[] {
  const checker = program.getTypeChecker();
  const found: WriteEnd[] = [];
  const pathOf = (node: ts.Node) => node.getSourceFile().fileName.slice(root.length);
  const isOurs = (node: ts.Node) =>
    node.getSourceFile().fileName.startsWith(root + "/src/") && !node.getSourceFile().isDeclarationFile;

  const symbolOf = (node: ts.Node): ts.Symbol | undefined => {
    const symbol = checker.getSymbolAtLocation(node);
    return symbol && symbol.flags & ts.SymbolFlags.Alias ? checker.getAliasedSymbol(symbol) : symbol;
  };
  const nameNode = (expression: ts.Expression): ts.Node =>
    ts.isPropertyAccessExpression(expression) ? expression.name : expression;

  /** The function under `src/` an expression names or is, through `useCallback` and a second name. */
  const functionOf = (expression: ts.Node | undefined, depth = 0): FunctionNode | undefined => {
    if (!expression || depth > 5) return undefined;
    if (ts.isArrowFunction(expression) || ts.isFunctionExpression(expression)) return expression;
    if (ts.isParenthesizedExpression(expression) || ts.isAsExpression(expression)) {
      return functionOf(expression.expression, depth + 1);
    }
    if (ts.isCallExpression(expression)) {
      const isMemo = /^(?:React\.)?useCallback$/.test(expression.expression.getText());
      return isMemo ? functionOf(expression.arguments[0], depth + 1) : undefined;
    }
    if (!ts.isIdentifier(expression) && !ts.isPropertyAccessExpression(expression)) return undefined;
    for (const declaration of symbolOf(nameNode(expression))?.declarations ?? []) {
      if (!isOurs(declaration)) continue;
      if ((ts.isFunctionDeclaration(declaration) || ts.isMethodDeclaration(declaration)) && declaration.body) return declaration;
      if (ts.isVariableDeclaration(declaration) || ts.isPropertyAssignment(declaration)) {
        const inner = functionOf(declaration.initializer, depth + 1);
        if (inner) return inner;
      }
    }
    return undefined;
  };

  const isMutation = (type: ts.Type) => {
    const present = checker.getNonNullableType(type);
    return (
      checker.getPropertyOfType(present, "mutate") !== undefined &&
      checker.getPropertyOfType(present, "isError") !== undefined
    );
  };
  const isClient = (type: ts.Type) =>
    checker.getPropertyOfType(type, "interceptors") !== undefined &&
    checker.getPropertyOfType(type, "post") !== undefined;
  const answersPromise = (call: ts.CallExpression) => {
    const type = checker.getTypeAtLocation(call);
    const parts = type.isUnion() ? type.types : [type];
    return parts.some((part) => checker.getPropertyOfType(part, "then") !== undefined);
  };
  /** A call through a parameter, or a member of one (a component's props). */
  const isHandedIn = (callee: ts.Expression): boolean => {
    if (ts.isPropertyAccessExpression(callee)) return isHandedIn(callee.expression);
    if (!ts.isIdentifier(callee)) return false;
    return (symbolOf(callee)?.declarations ?? []).some((declaration) => {
      let at: ts.Node = declaration;
      while (ts.isBindingElement(at) || ts.isObjectBindingPattern(at)) at = at.parent;
      return ts.isParameter(at);
    });
  };

  const holdsWrite = new Map<FunctionNode, boolean>();
  const functionWrites = (node: FunctionNode): boolean => {
    const known = holdsWrite.get(node);
    if (known !== undefined) return known;
    holdsWrite.set(node, false);
    // A helper's own parameter is judged at its caller, where the callback is written.
    const writes = node.body !== undefined && sendsWrite(node.body, false);
    holdsWrite.set(node, writes);
    return writes;
  };
  const isWriteCall = (call: ts.CallExpression, handedIn: boolean): boolean => {
    const { expression: callee } = call;
    if (ts.isPropertyAccessExpression(callee)) {
      const holder = checker.getTypeAtLocation(callee.expression);
      if (/^mutate(?:Async)?$/.test(callee.name.text) && isMutation(holder)) return true;
      if (CLIENT_WRITES.has(callee.name.text) && isClient(holder)) return !isReadByPost(call);
    }
    const target = functionOf(callee);
    if (target) return functionWrites(target);
    if (ts.isIdentifier(callee) && isMutateMember(callee)) return true;
    return handedIn && isHandedIn(callee) && answersPromise(call);
  };
  /** `const { mutateAsync: send } = useX()`. */
  const isMutateMember = (callee: ts.Identifier) =>
    (symbolOf(callee)?.declarations ?? []).some(
      (declaration) =>
        ts.isBindingElement(declaration) &&
        /^mutate(?:Async)?$/.test((declaration.propertyName ?? declaration.name).getText()),
    );
  /** Whether `node` sends a write itself: not in a function it only declares. */
  const sendsWrite = (node: ts.Node, handedIn = true): boolean => {
    if (ts.isCallExpression(node) && isWriteCall(node, handedIn)) return true;
    return (
      ts.forEachChild(node, (child) => {
        if (ts.isFunctionLike(child) && !isRunHere(child)) return false;
        return sendsWrite(child, handedIn) || undefined;
      }) ?? false
    );
  };
  /** A callback handed to a call (`withClientTimeout(ms, () => ...)`, `ids.map(...)`) runs with it. */
  const isRunHere = (node: ts.Node) =>
    (ts.isArrowFunction(node) || ts.isFunctionExpression(node)) && ts.isCallExpression(node.parent);

  const hasWords = (node: ts.Node): boolean => {
    if (ts.isTemplateExpression(node)) {
      return [node.head.text, ...node.templateSpans.map((span) => span.literal.text)].some((text) => /\S+ \S*/.test(text));
    }
    if (ts.isJsxText(node)) return /\S \S/.test(node.text);
    if (!ts.isStringLiteralLike(node) && !ts.isIdentifier(node) && !ts.isPropertyAccessExpression(node)) return false;
    if (ts.isIdentifier(node) && ts.isPropertyAccessExpression(node.parent) && node.parent.name === node) return false;
    const type = checker.getTypeAtLocation(node);
    return type.isStringLiteral() && /\S \S/.test(type.value);
  };
  const isConsole = (node: ts.Node) =>
    ts.isCallExpression(node) && /^console\./.test(node.expression.getText());
  /** A class list, a query key, or an import is no sentence. */
  const isNoSentence = (node: ts.Node) =>
    ts.isTypeNode(node) ||
    ((ts.isPropertyAssignment(node) || ts.isJsxAttribute(node)) && node.name.getText() === "className");

  /** A text compared with is read, not said. */
  const isCompared = (node: ts.Node) =>
    ts.isBinaryExpression(node.parent) && /^[!=]==?$/.test(node.parent.operatorToken.getText());

  const words = (node: ts.Node, seen = new Set<ts.Node>()): boolean => {
    if (seen.has(node) || isConsole(node) || isNoSentence(node)) return false;
    if (isCompared(node) && !ts.isCallExpression(node)) return false;
    seen.add(node);
    if (hasWords(node)) return true;
    if (ts.isCallExpression(node)) {
      const target = functionOf(node.expression);
      if (target?.body && pathOf(target) !== OWNER && words(target.body, seen)) return true;
    }
    return ts.forEachChild(node, (child) => words(child, seen) || undefined) ?? false;
  };

  const isJudge = (node: ts.Node): boolean => {
    if (!ts.isIdentifier(node) || !JUDGES.has(node.text)) return false;
    return (symbolOf(node)?.declarations ?? []).some((declaration) => pathOf(declaration) === OWNER);
  };
  const mentions = (node: ts.Node, symbols: ReadonlySet<ts.Symbol>): boolean => {
    if (ts.isIdentifier(node)) {
      const symbol = symbolOf(node);
      if (symbol && symbols.has(symbol)) return true;
    }
    return ts.forEachChild(node, (child) => mentions(child, symbols) || undefined) ?? false;
  };
  /** Whether `node` names a judge, or hands the error on to a function that does. */
  const judges = (node: ts.Node, error: ReadonlySet<ts.Symbol> | null, seen = new Set<ts.Node>()): boolean => {
    if (seen.has(node)) return false;
    seen.add(node);
    if (isJudge(node)) return true;
    if (ts.isCallExpression(node)) {
      const target = functionOf(node.expression);
      const handsOn = error === null || node.arguments.some((argument) => mentions(argument, error));
      if (target?.body && handsOn) {
        if (judges(target.body, null, seen)) return true;
        if (target.parameters.some((p) => p.initializer && judges(p.initializer, null, seen))) return true;
      }
    }
    return ts.forEachChild(node, (child) => judges(child, error, seen) || undefined) ?? false;
  };

  const enclosing = (node: ts.Node): string => {
    for (let at: ts.Node | undefined = node; at; at = at.parent) {
      if ((ts.isFunctionDeclaration(at) || ts.isMethodDeclaration(at) || ts.isClassDeclaration(at)) && at.name) return at.name.getText();
      if (ts.isArrowFunction(at) || ts.isFunctionExpression(at)) {
        let holder: ts.Node = at.parent;
        while (ts.isCallExpression(holder) || ts.isParenthesizedExpression(holder)) holder = holder.parent;
        if (ts.isVariableDeclaration(holder)) return holder.name.getText();
      }
    }
    return "the module";
  };
  const report = (node: ts.Node, what: string, problem: WriteEnd["problem"]) => {
    const line = node.getSourceFile().getLineAndCharacterOfPosition(node.getStart()).line + 1;
    found.push({ file: pathOf(node), line, place: `${enclosing(node)}: ${what}`, problem });
  };

  const symbolsIn = (name: ts.BindingName | undefined): Set<ts.Symbol> => {
    const symbols = new Set<ts.Symbol>();
    const add = (node: ts.BindingName) => {
      if (ts.isIdentifier(node)) {
        const symbol = checker.getSymbolAtLocation(node);
        if (symbol) symbols.add(symbol);
      } else for (const element of node.elements) if (ts.isBindingElement(element)) add(element.name);
    };
    if (name) add(name);
    return symbols;
  };
  const judgeHandler = (node: ts.Node, body: ts.Node, error: ReadonlySet<ts.Symbol>, what: string) => {
    if (words(body) && !judges(body, error)) report(node, what, "one sentence for every cause");
  };
  const judgeCallback = (node: ts.Node, callback: ts.Expression, what: string) => {
    if (isJudge(callback)) return;
    const target = functionOf(callback);
    // A handler handed in from elsewhere is judged where it is written.
    if (target?.body) judgeHandler(node, target.body, symbolsIn(target.parameters[0]?.name), what);
  };

  const boundedBy = (node: ts.Node): boolean => {
    for (let at: ts.Node | undefined = node.parent; at; at = at.parent) {
      if (ts.isCallExpression(at) && at.expression.getText() === "withClientTimeout") return true;
    }
    return false;
  };
  const isBoundedClient = (holder: ts.Expression) => {
    const symbol = symbolOf(holder);
    return (symbol?.declarations ?? []).some((declaration) => boundedClients.includes(`${pathOf(declaration)}#${symbol?.name === "default" ? "default" : declarationName(declaration)}`));
  };
  const declarationName = (declaration: ts.Declaration) =>
    ts.isVariableDeclaration(declaration) ? declaration.name.getText() : ts.isExportAssignment(declaration) ? "default" : "";

  /** Whether the call names a limit of its own that is none: no number, or one past the longest. */
  const limitIsNone = (call: ts.CallExpression): boolean => {
    for (const argument of call.arguments) {
      if (!ts.isObjectLiteralExpression(argument)) continue;
      for (const property of argument.properties) {
        if (property.name?.getText() !== "limitMs") continue;
        const value = ts.isPropertyAssignment(property) ? property.initializer : property.name;
        const limit = checker.getTypeAtLocation(value);
        if (!(limit.flags & ts.TypeFlags.NumberLike)) return true;
        if (limit.isNumberLiteral() && !(limit.value > 0 && limit.value <= longestMs)) return true;
        if (/\bInfinity$|POSITIVE_INFINITY$/.test(value.getText())) return true;
      }
    }
    return false;
  };
  const judgeSend = (call: ts.CallExpression) => {
    const { expression: callee } = call;
    if (ts.isIdentifier(callee) && isClient(checker.getTypeAtLocation(callee))) {
      if (!boundedBy(call)) report(call, `${callee.text}(...)`, "no limit");
      return;
    }
    if (!ts.isPropertyAccessExpression(callee) || !isClient(checker.getTypeAtLocation(callee.expression))) return;
    const member = callee.name.text;
    const target = call.arguments[0]?.getText().replace(/\s+/g, " ") ?? "";
    const what = `${callee.expression.getText()}.${member}(${target.slice(0, 80)})`;
    if (PAST_THE_LIMIT.has(member)) {
      if (!(member === "create" && callee.expression.getText() === "axios") && !boundedBy(call)) report(call, what, "no limit");
    } else if (CLIENT_WRITES.has(member)) {
      const bounded = boundedBy(call) || (isBoundedClient(callee.expression) && !limitIsNone(call));
      if (!bounded) report(call, what, "no limit");
    }
  };

  const visit = (node: ts.Node): void => {
    if (ts.isTryStatement(node) && node.catchClause && sendsWrite(node.tryBlock)) {
      const { block, variableDeclaration } = node.catchClause;
      judgeHandler(node.catchClause, block, symbolsIn(variableDeclaration?.name), "catch");
    }
    if (ts.isCallExpression(node)) {
      judgeSend(node);
      const { expression: callee } = node;
      if (ts.isPropertyAccessExpression(callee) && sendsWrite(callee.expression)) {
        const index = callee.name.text === "catch" ? 0 : callee.name.text === "then" ? 1 : -1;
        const callback = index < 0 ? undefined : node.arguments[index];
        if (callback) judgeCallback(node, callback, `.${callee.name.text}(...)`);
      }
      const isMutationHook = callee.getText() === "useMutation";
      const isMutate =
        ts.isPropertyAccessExpression(callee) &&
        /^mutate(?:Async)?$/.test(callee.name.text) &&
        isMutation(checker.getTypeAtLocation(callee.expression));
      if (isMutationHook || isMutate || (ts.isIdentifier(callee) && isMutateMember(callee))) {
        for (const options of node.arguments) {
          if (!ts.isObjectLiteralExpression(options)) continue;
          for (const property of options.properties) {
            if (property.name?.getText() !== "onError") continue;
            if (ts.isPropertyAssignment(property)) judgeCallback(property, property.initializer, "onError");
            else if (ts.isMethodDeclaration(property) && property.body) {
              judgeHandler(property, property.body, symbolsIn(property.parameters[0]?.name), "onError");
            }
          }
        }
      }
      const owner = symbolOf(nameNode(callee));
      const lost = node.arguments[1];
      if (lost && TAKES_LOST_TEXT.has(owner?.name ?? "") && pathOf(node) !== OWNER) {
        const type = checker.getTypeAtLocation(lost);
        const text = type.isStringLiteral() ? type.value : lost.getText();
        if (/\bfail/i.test(text)) report(node, owner?.name ?? "", "a lost answer called failed");
      }
    }
    // A mutation's own `error` or `isError`, shown where the page is drawn.
    if (
      ts.isPropertyAccessExpression(node) &&
      (node.name.text === "error" || node.name.text === "isError") &&
      isMutation(checker.getTypeAtLocation(node.expression))
    ) {
      let shown: ts.Node = node;
      while (shown.parent && !ts.isJsxExpression(shown) && !ts.isStatement(shown)) shown = shown.parent;
      const names = new Set([symbolOf(nameNode(node.expression))].filter((s): s is ts.Symbol => s !== undefined));
      judgeHandler(node, shown, names, `${node.expression.getText()}.${node.name.text}`);
    }
    ts.forEachChild(node, visit);
  };

  for (const file of files) {
    const source = program.getSourceFile(file);
    if (!source) throw new Error(`the program has no ${file}`);
    visit(source);
  }
  return found;
}
