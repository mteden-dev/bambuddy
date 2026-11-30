/**
 * Fork: helpers for print hours copied from the printer (utils/printerHours).
 */

import { describe, it, expect } from 'vitest';

import { hoursSetDay, hoursSinceSet, parseHours } from '../../utils/printerHours';

describe('parseHours', () => {
  it('reads whole and decimal hours, with a comma too', () => {
    expect(parseHours('1165')).toBe(1165);
    expect(parseHours(' 980,5 ')).toBe(980.5);
    expect(parseHours('0')).toBe(0);
  });

  it('refuses what is not a number of hours', () => {
    expect(parseHours('')).toBeNull();
    expect(parseHours('-3')).toBeNull();
    expect(parseHours('12h')).toBeNull();
    expect(parseHours('1e3')).toBeNull();
    expect(parseHours('2000000')).toBeNull();
  });
});

describe('hoursSinceSet', () => {
  it('is what was counted since, never below zero, and null while never set', () => {
    expect(hoursSinceSet(1214.4, 1200)).toBeCloseTo(14.4);
    expect(hoursSinceSet(10, 12)).toBe(0);
    expect(hoursSinceSet(10, null)).toBeNull();
    expect(hoursSinceSet(10, undefined)).toBeNull();
  });
});

describe('hoursSetDay', () => {
  it('writes the day as the language does', () => {
    expect(hoursSetDay('2026-11-30T09:00:00+00:00', 'pl')).toBe('30.11');
    expect(hoursSetDay(null, 'pl')).toBeNull();
    expect(hoursSetDay('not a date', 'pl')).toBeNull();
  });
});
