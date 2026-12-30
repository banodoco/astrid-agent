/**
 * The keys a person reads a script with: the left and right arrows and Space move
 * to the previous and the next card, in Rehearse and while recording alike.
 *
 * They are ignored in a field, where the arrows and Space belong to the text, and
 * Space is ignored on a button, where it presses the button and must not also
 * move the reading on.
 */
import type { KeyboardEvent } from 'react';

/** Which way a key moves the reading, or `null` when it is not one of the reading keys here. */
export function readingKey(event: KeyboardEvent<HTMLElement>): 'previous' | 'next' | null {
  if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return null;
  if (inField(event.target)) return null;
  if (event.key === ' ' && isControl(event.target)) return null;
  if (event.key === 'ArrowLeft') return 'previous';
  if (event.key === 'ArrowRight' || event.key === ' ') return 'next';
  return null;
}

/** True while the focus is in something a person types into, where Space and the arrows belong to the field. */
function inField(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (element === null || typeof element.tagName !== 'string') return false;
  const tag = element.tagName.toLowerCase();
  return tag === 'input' || tag === 'textarea' || tag === 'select' || element.isContentEditable === true;
}

/** True while the focus is on something Space would press, so it must not also move the reading on. */
function isControl(target: EventTarget | null): boolean {
  const element = target as HTMLElement | null;
  if (element === null || typeof element.closest !== 'function') return false;
  return element.closest('button, a, summary') !== null;
}

/** Milliseconds as `m:ss`. */
export function clock(milliseconds: number): string {
  const seconds = Math.max(0, Math.floor(milliseconds / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}
