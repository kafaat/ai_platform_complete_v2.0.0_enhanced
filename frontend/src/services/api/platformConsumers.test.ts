/// <reference types="node" />
// @vitest-environment node
// Screen evidence for the reviewed Platform operations. The legacy text corpus is
// deliberately insufficient here, even if it contains the entire literal URL.
import { readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import ts from 'typescript';
import { expect, it } from 'vitest';

const review: Record<string, { consumer: string; call_chain?: string[] }> =
  JSON.parse(readFileSync('../config/platform_http_operations.json', 'utf8')).review;
const sources = new Map<string, ts.SourceFile>();
function parse(file: string, source: string) {
  return ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
}
function load(file: string) {
  if (!/^(services|hooks|components|sections)\//.test(file) ||
      /(^|\/)(?:\.\.|tests?|__tests__|mocks|__mocks__|e2e)(\/|$)|\.(test|spec|stories|d)\./.test(file)) {
    throw new Error('Not a production client ' + file);
  }
  if (!sources.has(file)) sources.set(file, parse(file, readFileSync(join('src', file), 'utf8')));
  return sources.get(file)!;
}

function find(node: ts.Node, matches: (child: ts.Node) => boolean): boolean {
  return matches(node) || Boolean(ts.forEachChild(node, child => find(child, matches) || undefined));
}

function declaration(src: ts.SourceFile, name: string) {
  for (const statement of src.statements) {
    if (ts.isFunctionDeclaration(statement) && statement.name?.text === name) return statement.body;
    if (ts.isVariableStatement(statement)) {
      const item = statement.declarationList.declarations.find(d => d.name.getText(src) === name);
      if (item) return item.initializer;
    }
  }
}

function callsEndpoint(src: ts.SourceFile, name: string, operation: string) {
  const body = declaration(src, name);
  return !!body && find(body, n => {
    if (!ts.isCallExpression(n) || !ts.isPropertyAccessExpression(n.expression) ||
        n.expression.expression.getText(src) !== 'kongApi') return false;
    const arg = n.arguments[0];
    if (!arg) return false;
    const url = ts.isIdentifier(arg) ? declaration(src, arg.text) : arg;
    if (!url) return false;
    const path = ts.isStringLiteralLike(url) ? url.text : ts.isTemplateExpression(url)
      ? url.head.text + url.templateSpans.map(span => '{}' + span.literal.text).join('') : null;
    return path !== null && n.expression.name.text.toUpperCase() + ' ' + path ===
      operation.replace(/\{[^}/]+\}/g, '{}');
  });
}

function uses(src: ts.SourceFile, name: string, origin: string, scope?: string) {
  const imported = src.statements.some(s => {
    if (!ts.isImportDeclaration(s) || !ts.isStringLiteral(s.moduleSpecifier) ||
        !s.importClause || s.importClause.isTypeOnly) return false;
    const from = resolve(dirname(src.fileName), s.moduleSpecifier.text);
    if (from !== resolve(origin.replace(/\.tsx?$/, ''))) return false;
    const names = s.importClause.namedBindings;
    return s.importClause.name?.text === name ||
      (names && ts.isNamedImports(names) && names.elements.some(e =>
        !e.isTypeOnly && e.name.text === name && (!e.propertyName || e.propertyName.text === name)));
  });
  // A keyed child can live in the same file as its wrapper. Require both
  // declarations and the call in that wrapper, never just a matching file.
  const local = scope && scope !== name && src.fileName === origin && !!declaration(src, name);
  const body = scope ? declaration(src, scope) : src;
  return !!(imported || local) && !!body && find(body, n =>
    (ts.isCallExpression(n) && n.expression.getText(src) === name) ||
    ((ts.isJsxSelfClosingElement(n) || ts.isJsxOpeningElement(n)) && n.tagName.getText(src) === name));
}

for (const [key, row] of Object.entries(review)) {
  if (row.consumer !== 'web') continue;
  it('traces client and screen for ' + key, () => {
    const chain = row.call_chain!;
    expect(callsEndpoint(load(chain[0]), chain[1], key)).toBe(true);
    for (let i = 2; i < chain.length; i += 2) {
      expect(uses(load(chain[i]), chain[i - 1], chain[i - 2], chain[i + 1])).toBe(true);
    }
  });
}

it('rejects a deleted caller even with its import, comment and route constant intact', () => {
  const file = parse('sections/Wall.tsx',
    "import { check } from '../services/api'; const path = '/api/v1/devices/fleet-health'; // check()");
  expect(uses(file, 'check', 'services/api.ts')).toBe(false);
  expect(() => load('sections/Wall.test.tsx')).toThrow(/production/);
});

it.each(["// kongApi.get(route)\n", "kongApi.post(route)", "kongApi.get('/devices/fleet-health')"])(
  'does not accept a dead constant or a changed request %s', body => {
    const api = parse('api.ts',
      "const route = '/api/v1/devices/fleet-health'; export function check() {" + body + "}");
    expect(callsEndpoint(api, 'check', 'GET /api/v1/devices/fleet-health')).toBe(false);
  });

it('requires the local review component to be rendered by the named wrapper', () => {
  const file = 'components/Wrapper.tsx';
  const page = parse(file, 'function Review(){ return null; } function Panel(){return <Review />;} function Elsewhere(){return null;}');
  expect(uses(page, 'Review', file, 'Panel')).toBe(true);
  expect(uses(page, 'Review', file, 'Elsewhere')).toBe(false);
  expect(uses(page, 'Review', file)).toBe(false);
});
