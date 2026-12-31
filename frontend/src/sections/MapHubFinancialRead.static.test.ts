import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import * as ts from 'typescript';
import { describe, expect, it } from 'vitest';

const source = readFileSync(join(process.cwd(), 'src/sections/MapHub.tsx'), 'utf8');

describe('MapHub financial read wiring', () => {
  it('passes each same-scope retained read and a separate failure flag to the actual card', () => {
    const file = ts.createSourceFile('MapHub.tsx', source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
    const printer = ts.createPrinter({ removeComments: true });
    const compact = (node: ts.Node) => printer.printNode(ts.EmitHint.Unspecified, node, file).replace(/\s+/g, '');
    const vars = new Map<string, string>();
    const cards: ts.JsxSelfClosingElement[] = [];
    const visit = (node: ts.Node): void => {
      if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.initializer) {
        vars.set(node.name.text, compact(node.initializer));
      }
      if (ts.isJsxSelfClosingElement(node) && ts.isIdentifier(node.tagName) && node.tagName.text === 'SeasonProfitabilityCard') {
        cards.push(node);
      }
      ts.forEachChild(node, visit);
    };
    visit(file);
    expect(cards).toHaveLength(1);
    const attrs = cards[0].attributes.properties.filter((p): p is ts.JsxAttribute => ts.isJsxAttribute(p));
    for (const [prop, variable, query] of [
      ['profitability', 'profitabilityData', 'profitabilityQ'],
      ['summary', 'ledgerSummaryData', 'ledgerSummaryQ'],
      ['variance', 'varianceData', 'varianceQ'],
      ['economicState', 'economicStateData', 'economicStateQ'],
    ]) {
      expect(vars.get(variable)).toBe(`financialQueryData(${query})`);
      const attr = attrs.find(p => p.name.getText(file) === prop);
      expect(attr?.initializer && compact(attr.initializer)).toBe(`{${variable}}`);
    }
    expect(vars.get('financialReadFailed')).toBe('[profitabilityQ,ledgerSummaryQ,varianceQ,economicStateQ].some(q=>q.isError)');
    const errorAttr = attrs.find(p => p.name.getText(file) === 'readFailed');
    expect(errorAttr?.initializer && compact(errorAttr.initializer)).toBe('{financialReadFailed}');
  });
});
