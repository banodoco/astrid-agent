/**
 * How the views reach what the person has typed: the registry the session
 * keeps above them, and the document it is about. A view that is left or
 * rebuilt reads the same words back; none of them is kept in a view.
 */
import { createContext, useContext, useSyncExternalStore } from 'react';
import type { Typed } from './typed';

export interface TypedScope {
  readonly typed: Typed;
  /** The open script's document, or `null` where no script is open (the start view). */
  readonly documentId: string | null;
}

export const TypedContext = createContext<TypedScope | null>(null);

/** The registry and document in scope, re-read whenever the registry changes. */
export function useTyped(): TypedScope {
  const scope = useContext(TypedContext);
  if (scope === null) throw new Error('the Recorder views are only drawn inside the panel');
  useSyncExternalStore(scope.typed.subscribe, scope.typed.version);
  return scope;
}
