/**
 * The button that adds one take on this device to Astrid, and what it says while it works and when
 * it could not. Pressing it is the only thing that sends anything: the walk itself is `addToAstrid.ts`.
 *
 * It says what is happening in a few words, and what went wrong in a sentence that ends with where
 * the take is. A take that could not be added is still here, so the button then reads Try again.
 */
import { canAdd, type AstridHost } from '../../addToAstrid';
import type { LocalTake } from '../../localTakes';
import type { RecorderServices } from '../../services';
import { useAdder } from './useAdder';

const BUTTON =
  'rounded-sm border border-border px-2 py-1 text-xs text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60 disabled:hover:bg-transparent';
const PRIMARY =
  'rounded-sm bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground hover:opacity-90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60';

export interface AddToAstridProps {
  readonly services: RecorderServices;
  readonly host: AstridHost;
  readonly take: LocalTake;
  /** The label when nothing has been tried yet. */
  readonly label?: string;
  /** The larger button of the screen after a take. */
  readonly primary?: boolean;
}

export function AddToAstrid({ services, host, take, label = 'Add to Astrid', primary = false }: AddToAstridProps) {
  const { adder } = services;
  const state = useAdder(adder).adds.get(take.id);
  if (take.state === 'recording' || !canAdd(host)) return null;
  const working = state?.kind === 'working';

  return (
    <>
      <button
        type="button"
        className={primary ? PRIMARY : BUTTON}
        disabled={working}
        aria-busy={working}
        onClick={() => void adder.add(take, host)}
      >
        {working ? state.step : state?.kind === 'problem' ? 'Try again' : label}
      </button>
      {state?.kind === 'problem' || (state?.kind === 'added' && state.message !== null) ? (
        <p className="basis-full text-xs leading-relaxed text-foreground" role="alert" data-testid="astrid-recorder-add-problem">
          {state.message}
        </p>
      ) : null}
    </>
  );
}
