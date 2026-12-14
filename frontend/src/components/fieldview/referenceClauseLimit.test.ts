import { expect, test } from 'vitest';
import { referenceClauseLimit } from './referenceClauseLimit';

const cases: [string, unknown, string | null][] = [
  ['strict ECe maximum', {limit_kind:'max',unit:'dS/m',upper:4,upper_inclusive:false}, '< 4 dS/m'],
  ['inclusive maximum', {limit_kind:'max',unit:'%',upper:15,upper_inclusive:true}, '≤ 15 %'],
  ['minimum', {limit_kind:'min',unit:'cm',lower:50}, '≥ 50 cm'],
  ['range', {limit_kind:'range',unit:'pH',lower:6.5,upper:8.4,upper_inclusive:true}, '6.5 ≤ x ≤ 8.4 pH'],
  ['strict range', {limit_kind:'range',unit:'pH',lower:6.5,upper:8.4,upper_inclusive:false}, '6.5 ≤ x < 8.4 pH'],
  ['FAO29 recorded bands', {limit_kind:'bands',unit:'dS/m',bands:[['none',0,0.7],['slight',0.7,3],['severe',3,null]],bands_upper_inclusive:['slight'],pass_labels:['none']}, 'none: 0 ≤ x < 0.7 dS/m · slight: 0.7 ≤ x ≤ 3 dS/m · severe: 3 < x dS/m | الشرائح المطابقة مرجعيًا: none'],
  ['missing strictness', {limit_kind:'max',unit:'dS/m',upper:4}, null],
  ['missing unit', {limit_kind:'min',lower:5}, null],
  ['malformed range', {limit_kind:'range',unit:'pH',lower:9,upper:2,upper_inclusive:true}, null],
  ['invalid numeric', {limit_kind:'max',unit:'dS/m',upper:Infinity,upper_inclusive:true}, null],
  ['unknown pass label', {limit_kind:'bands',unit:'dS/m',bands:[['a',0,null]],bands_upper_inclusive:[],pass_labels:['b']}, null],
  ['overlapping bands', {limit_kind:'bands',unit:'dS/m',bands:[['a',0,2],['b',1,null]],bands_upper_inclusive:[],pass_labels:['a']}, null],
  ['unknown inclusivity', {limit_kind:'bands',unit:'dS/m',bands:[['a',0,null]],bands_upper_inclusive:['b'],pass_labels:['a']}, null],
  ['open band marked inclusive', {limit_kind:'bands',unit:'dS/m',bands:[['a',0,2],['b',2,null]],bands_upper_inclusive:['b'],pass_labels:['a']}, null],
  ['missing bands metadata', {limit_kind:'bands',unit:'dS/m',bands:[['a',0,null]],pass_labels:['a']}, null],
  ['unknown criterion', {limit_kind:'other',unit:'dS/m'}, null],
];
for (const [name, input, expected] of cases) {
  test(name, () => expect(referenceClauseLimit(input)).toBe(expected));
}
