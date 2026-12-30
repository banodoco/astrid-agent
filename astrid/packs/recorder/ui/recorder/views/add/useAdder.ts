/**
 * The adder, as the views read it: it lives outside any view (see `addToAstrid.ts`), so this only
 * subscribes. What is being added, what went wrong and which placements are under way survive the
 * view being closed and drawn again.
 */
import { useSyncExternalStore } from 'react';
import type { AdderSnapshot, TakeAdder } from '../../addToAstrid';

export function useAdder(adder: TakeAdder): AdderSnapshot {
  return useSyncExternalStore(adder.subscribe, adder.getSnapshot);
}
