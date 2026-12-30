import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import * as ts from 'typescript';
import { describe, expect, it } from 'vitest';

// Inspect parsed executable expressions: comments and string decoys are not wiring.
const source = readFileSync(join(process.cwd(), 'src/sections/MapHub.tsx'), 'utf8');
const expectedSelection = 'selectLifecycleMpcSeason(fieldId,seasonsQ.data,seasonsQ.isError||seasonsQ.isPlaceholderData)';

function readComposition(value: string) {
  const file = ts.createSourceFile('MapHub.tsx', value, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const printer = ts.createPrinter({ removeComments: true });
  const compact = (node: ts.Node | undefined) => node
    ? printer.printNode(ts.EmitHint.Unspecified, node, file).replace(/\s+/g, '')
    : '';
  const selections: ts.VariableDeclaration[] = [];
  const cards: ts.JsxSelfClosingElement[] = [];
  const visit = (node: ts.Node): void => {
    if (ts.isVariableDeclaration(node) && ts.isIdentifier(node.name) && node.name.text === 'lifecycleMpcSeasonId') {
      selections.push(node);
    }
    if (ts.isJsxSelfClosingElement(node) && ts.isIdentifier(node.tagName) && node.tagName.text === 'PumpingCostScenarioCard') {
      cards.push(node);
    }
    ts.forEachChild(node, visit);
  };
  visit(file);
  if (selections.length !== 1 || cards.length !== 1) {
    throw new Error('Expected exactly one lifecycle season declaration and one pumping card');
  }
  const attribute = (name: string) => {
    const matches = cards[0].attributes.properties.filter(
      (prop): prop is ts.JsxAttribute => ts.isJsxAttribute(prop) && ts.isIdentifier(prop.name) && prop.name.text === name,
    );
    const initializer = matches.length === 1 ? matches[0].initializer : undefined;
    return initializer && ts.isJsxExpression(initializer) ? compact(initializer.expression) : '';
  };
  return { selection: compact(selections[0].initializer), attribute };
}

const { selection, attribute } = readComposition(source);

describe('MapHub persisted MPC season composition (MH1–MH6)', () => {
  it('uses the owner-scoped selector, not the farm-book fallback (MH1)', () => {
    expect(selection).toBe(expectedSelection);
  });
  it('fails closed on an owner query error (MH2)', () => {
    expect(selection).toContain(',seasonsQ.isError||');
  });
  it('fails closed on placeholder owner data (MH3)', () => {
    expect(selection).toContain('||seasonsQ.isPlaceholderData)');
  });
  it('invalidates card state on owner, field or confirmed season change (MH4)', () => {
    expect(attribute('key')).toBe("JSON.stringify(['pumping-cost',drawingOwnerScope,selected.id,lifecycleMpcSeasonId,selected.area])");
  });
  it('passes the confirmed season and existing owner context to the real card (MH5)', () => {
    expect(attribute('authScope')).toBe('drawingOwnerScope');
    expect(attribute('fieldId')).toBe('selected.id');
    expect(attribute('activeSeasonId')).toBe('lifecycleMpcSeasonId');
  });
  it('ignores a commented-out selector beside the wrong active season (MW6)', () => {
    const mutated = source.replace(
      /const lifecycleMpcSeasonId\s*=\s*[^;]+;/,
      `const lifecycleMpcSeasonId = activeSeasonId /* =${expectedSelection}; */;`,
    );
    expect(mutated).not.toBe(source);
    expect(readComposition(mutated).selection).toBe('activeSeasonId');
    expect(readComposition(mutated).selection).not.toBe(expectedSelection);
  });
});
