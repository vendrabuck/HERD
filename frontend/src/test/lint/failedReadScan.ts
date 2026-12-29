/**
 * The scan behind `failedReads.test.ts`: every place in a set of files that
 * takes what a read answered and drops whether it failed.
 *
 * It asks the type checker, not the text, so a hook under any name counts, and
 * so does a wrapper that hands its query on. A READ is a value whose type has
 * both `data` and `isError` and is no mutation (`mutate`): what `useQuery`
 * returns, and every slice of it a helper declares (`LoadableQuery`, `ListRead`).
 * A list of reads (`useQueries`) counts as one read.
 *
 * Every name a read is given (a `const`, a parameter, a destructured member) is
 * one PLACE, and so is every read used without a name (`useX().data`). What a
 * place takes is gathered over its whole scope: each member read, through
 * `q.member`, `q?.member`, `q["member"]`, or `const { member } = q`; for a list,
 * also what the callbacks of its own methods take (`queries.some((q) => q.isError)`).
 *
 * A place passes when it takes a member that says the read failed
 * (`FAILURE`), hands the whole read on to something that can still see one (a
 * parameter, prop, or variable whose type is a read, a `return`, an object
 * literal, a `...rest`), or takes only members that say nothing of the outcome
 * (`NEUTRAL`). Otherwise it is reported.
 */
import * as ts from "typescript";

/**
 * Members that say a read failed. `isSuccess` and `isPending` do not: each is one
 * value for two states; nor does `isRefetchError`, which leaves out a first read.
 * A failure worked out from others (`!isPending && !data`) is refused: name it.
 */
const FAILURE: ReadonlySet<string> = new Set(["isError", "error", "status", "isLoadingError"]);
/** Members that say nothing of the outcome: asking again, and whether a request is out. */
const NEUTRAL: ReadonlySet<string> = new Set(["refetch", "isFetching", "isRefetching", "fetchStatus", "isPaused", "length"]);

export interface DroppedFailure {
  /** The file, from the root the scan was given. */
  file: string;
  /** The name the read has there, or the expression where it has none. */
  read: string;
  line: number;
  /** The members the place takes, sorted. */
  takes: string[];
}

interface Place {
  file: string;
  read: string;
  line: number;
  takes: Set<string>;
  handedOn: boolean;
}

export function droppedFailures(program: ts.Program, root: string, files: readonly string[]): DroppedFailure[] {
  const checker = program.getTypeChecker();

  const isRead = (type: ts.Type | undefined): boolean => {
    if (!type || type.flags & (ts.TypeFlags.Any | ts.TypeFlags.Unknown)) return false;
    // The apparent type: a type parameter reads as what it extends.
    const present = checker.getApparentType(checker.getNonNullableType(type));
    const parts = present.isUnion() ? present.types : [present];
    return (
      parts.length > 0 &&
      parts.every(
        (part) =>
          checker.getPropertyOfType(part, "data") !== undefined &&
          checker.getPropertyOfType(part, "isError") !== undefined &&
          checker.getPropertyOfType(part, "mutate") === undefined,
      )
    );
  };
  const isReadList = (type: ts.Type | undefined): boolean => {
    if (!type || type.flags & ts.TypeFlags.Any) return false;
    const present = checker.getNonNullableType(type);
    return (
      (checker.isArrayType(present) || checker.isTupleType(present)) &&
      isRead(checker.getIndexTypeOfType(present, ts.IndexKind.Number))
    );
  };
  const holdsRead = (type: ts.Type | undefined) => isRead(type) || isReadList(type);

  const bare = (node: ts.Expression): ts.Expression => {
    let inner = node;
    while (
      ts.isParenthesizedExpression(inner) ||
      ts.isNonNullExpression(inner) ||
      ts.isAsExpression(inner) ||
      ts.isSatisfiesExpression(inner)
    ) {
      inner = inner.expression;
    }
    return inner;
  };
  /** The outermost node that is still the same value as `node`. */
  const whole = (node: ts.Expression): ts.Expression => {
    let outer: ts.Expression = node;
    while (
      (ts.isParenthesizedExpression(outer.parent) ||
        ts.isNonNullExpression(outer.parent) ||
        ts.isAsExpression(outer.parent) ||
        ts.isSatisfiesExpression(outer.parent)) &&
      outer.parent.expression === outer
    ) {
      outer = outer.parent;
    }
    return outer;
  };

  const places: Place[] = [];

  for (const file of files) {
    const source = program.getSourceFile(file);
    if (!source) throw new Error(`the program has no ${file}`);
    const named = new Map<ts.Symbol, Place>();
    const unnamed = new Map<string, Place>();

    const newPlace = (node: ts.Node, read: string): Place => {
      const place: Place = {
        file: file.slice(root.length),
        read: read.replace(/\s+/g, " "),
        line: source.getLineAndCharacterOfPosition(node.getStart()).line + 1,
        takes: new Set(),
        handedOn: false,
      };
      places.push(place);
      return place;
    };
    const symbolOf = (node: ts.Identifier): ts.Symbol | undefined =>
      ts.isShorthandPropertyAssignment(node.parent)
        ? checker.getShorthandAssignmentValueSymbol(node.parent)
        : checker.getSymbolAtLocation(node);

    /** The place a read expression belongs to: its name's, its list's, or its own. */
    const placeOf = (expression: ts.Expression): Place => {
      const inner = bare(expression);
      if (ts.isIdentifier(inner)) {
        const symbol = symbolOf(inner);
        const place = symbol && named.get(symbol);
        if (place) return place;
      }
      if (ts.isElementAccessExpression(inner) && isReadList(checker.getTypeAtLocation(inner.expression))) {
        return placeOf(inner.expression);
      }
      const text = inner.getText();
      const known = ts.isCallExpression(inner) ? undefined : unnamed.get(text);
      const place = known ?? newPlace(inner, text.slice(0, 80));
      if (!known) unnamed.set(text, place);
      return place;
    };

    /** The list whose method takes the function `parameter` belongs to, if any. */
    const listBehind = (parameter: ts.Node): ts.Expression | undefined => {
      if (!ts.isParameter(parameter)) return undefined;
      const callback = parameter.parent;
      if (!ts.isArrowFunction(callback) && !ts.isFunctionExpression(callback)) return undefined;
      const call = callback.parent;
      if (!ts.isCallExpression(call) || !ts.isPropertyAccessExpression(call.expression)) return undefined;
      const list = call.expression.expression;
      return isReadList(checker.getTypeAtLocation(list)) ? list : undefined;
    };

    const declare = (node: ts.Node): void => {
      if (
        (ts.isVariableDeclaration(node) || ts.isParameter(node) || ts.isBindingElement(node)) &&
        ts.isIdentifier(node.name) &&
        holdsRead(checker.getTypeAtLocation(node.name))
      ) {
        const symbol = checker.getSymbolAtLocation(node.name);
        const list = listBehind(node);
        if (symbol) named.set(symbol, list ? placeOf(list) : newPlace(node, node.name.text));
      }
      ts.forEachChild(node, declare);
    };

    const gather = (node: ts.Node): void => {
      // const { data } = <read>, and ({ data }) => ... over a list of reads.
      if (ts.isObjectBindingPattern(node) && isRead(checker.getTypeAtLocation(node))) {
        const holder = node.parent;
        const from = listBehind(holder) ?? holder.initializer;
        const place = from ? placeOf(from) : newPlace(node, node.getText().slice(0, 80));
        for (const element of node.elements) {
          if (element.dotDotDotToken) place.handedOn = true;
          else {
            const key = element.propertyName ?? element.name;
            place.takes.add(ts.isStringLiteral(key) ? key.text : key.getText());
          }
        }
      }
      if (ts.isPropertyAccessExpression(node) && isRead(checker.getTypeAtLocation(node.expression))) {
        placeOf(node.expression).takes.add(node.name.text);
      }
      if (ts.isElementAccessExpression(node) && isRead(checker.getTypeAtLocation(node.expression))) {
        const key = node.argumentExpression;
        placeOf(node.expression).takes.add(ts.isStringLiteralLike(key) ? key.text : key.getText());
      }
      if (ts.isIdentifier(node) && isUse(node)) {
        const symbol = symbolOf(node);
        const place = symbol && named.get(symbol);
        if (place && handsOn(node)) place.handedOn = true;
      }
      ts.forEachChild(node, gather);
    };

    const isUse = (node: ts.Identifier): boolean => {
      const { parent } = node;
      const declares =
        (ts.isVariableDeclaration(parent) || ts.isParameter(parent) || ts.isBindingElement(parent)) &&
        parent.name === node;
      return !declares && !ts.isTypeQueryNode(parent);
    };

    /** Whether the whole read goes, here, to something that can still tell that it failed. */
    const handsOn = (node: ts.Identifier): boolean => {
      const value = whole(node);
      const { parent } = value;
      if ((ts.isPropertyAccessExpression(parent) || ts.isElementAccessExpression(parent)) && parent.expression === value) {
        return false;
      }
      if (ts.isVariableDeclaration(parent) && ts.isObjectBindingPattern(parent.name)) return false;
      // The value alone decides nothing: `if (q)`, `!q`, `q && x`, `q;`.
      if (ts.isExpressionStatement(parent) || ts.isPrefixUnaryExpression(parent)) return false;
      if (ts.isVoidExpression(parent) || ts.isTypeOfExpression(parent) || ts.isIfStatement(parent)) return false;
      if (ts.isConditionalExpression(parent) && parent.condition === value) return false;
      if (ts.isBinaryExpression(parent)) {
        const chooses =
          parent.operatorToken.kind === ts.SyntaxKind.QuestionQuestionToken ||
          parent.operatorToken.kind === ts.SyntaxKind.BarBarToken ||
          (parent.operatorToken.kind === ts.SyntaxKind.AmpersandAmpersandToken && parent.right === value);
        if (!chooses) return false;
      }
      // A hook's list of dependencies takes the read and shows nothing of it.
      if (ts.isArrayLiteralExpression(parent) && isDependencyList(parent)) return false;
      const wanted = checker.getContextualType(value);
      return wanted === undefined || holdsRead(wanted) || isTypeParameter(wanted);
    };
    const isDependencyList = (list: ts.ArrayLiteralExpression): boolean =>
      ts.isCallExpression(list.parent) &&
      list.parent.arguments.length > 1 &&
      list.parent.arguments[list.parent.arguments.length - 1] === list &&
      /(?:^|\.)use[A-Z]\w*$/.test(list.parent.expression.getText());
    const isTypeParameter = (type: ts.Type) => (type.flags & ts.TypeFlags.TypeParameter) !== 0;

    declare(source);
    gather(source);
  }

  return places
    .filter(({ takes, handedOn }) => {
      if (handedOn) return false;
      const taken = [...takes];
      return !taken.some((member) => FAILURE.has(member)) && !taken.every((member) => NEUTRAL.has(member));
    })
    .map(({ file, read, line, takes }) => ({ file, read, line, takes: [...takes].sort() }));
}
