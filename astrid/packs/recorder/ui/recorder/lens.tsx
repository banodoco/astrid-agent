/**
 * Lens view: the words as close to the top of the screen, and so to the camera, as they
 * can be; everything else at the bottom.
 *
 * The host gives the panel a bare full screen (the whole window, no title bar of its own and
 * Astrid's header and chat covered). Inside it the panel puts nothing above the words: the
 * stage is the words at the top, a small mirrored picture of the person behind them, and one
 * bar at the bottom that holds what the stage does (status, Previous, Next, Stop, the buttons
 * for the picture) and what the panel's header does (script, views, New script, the save
 * word) and the way out. A stage puts its controls into that bar with {@link InLensBar}, so it
 * writes them once for the sidebar, the ordinary full screen and lens view.
 *
 * Nothing here is part of recording. The picture is the live preview the engine already has, the
 * stage only decides where and how it is drawn, and hiding, moving or redrawing it never reaches
 * the engine.
 */
import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from 'react';
import { createPortal } from 'react-dom';
import type { RecorderEngine } from './engine';
import { LivePreview } from './views/record/Widgets';

/** What a person chose for lens view, kept in this browser. */
export interface LensChoice {
  /** Whether lens view was the last way the panel was used, so Record opens it again. */
  readonly lens: boolean;
  /** How visible the picture behind the words is, 0 to 100. */
  readonly visibility: number;
}

export const DEFAULT_LENS_CHOICE: LensChoice = { lens: false, visibility: 45 };

/** What a stage needs to know about lens view and to ask for it. */
export interface LensValue {
  /** The panel is in lens view now. */
  readonly bare: boolean;
  /** The host can give a lens view at all. */
  readonly canEnter: boolean;
  /** Lens view was how the panel was last used. */
  readonly wanted: boolean;
  /** Straight from a click: the browser lets full screen start only there. */
  readonly enter: () => void;
  readonly leave: () => void;
  readonly visibility: number;
  readonly setVisibility: (visibility: number) => void;
  /** Where a stage's controls go while the panel is in lens view. */
  readonly slot: HTMLElement | null;
}

const NO_LENS: LensValue = {
  bare: false,
  canEnter: false,
  wanted: false,
  enter: () => undefined,
  leave: () => undefined,
  visibility: DEFAULT_LENS_CHOICE.visibility,
  setVisibility: () => undefined,
  slot: null,
};

export const LensContext = createContext<LensValue>(NO_LENS);

export function useLens(): LensValue {
  return useContext(LensContext);
}

const QUIET_BUTTON =
  'rounded-sm border border-border px-3 py-1.5 text-sm text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50';

/** The way in, wherever the panel could be put into lens view. */
export function LensEnterButton({ className = QUIET_BUTTON }: { readonly className?: string }) {
  const lens = useLens();
  if (!lens.canEnter || lens.bare) return null;
  return (
    <button type="button" className={className} title="Read close to the camera, full screen" onClick={lens.enter}>
      Lens view
    </button>
  );
}

/**
 * A stage's controls. In lens view they join the one bar at the bottom; otherwise they are
 * drawn where they are written.
 */
export function InLensBar({
  className,
  order = 1,
  children,
}: {
  readonly className?: string;
  /** Where it stands in the bar, which does not depend on which of them was drawn first. */
  readonly order?: number;
  readonly children: ReactNode;
}) {
  const lens = useLens();
  if (!lens.bare) return <div className={className}>{children}</div>;
  if (lens.slot === null) return null;
  return createPortal(
    <div className={className} style={{ order }}>
      {children}
    </div>,
    lens.slot,
  );
}

// -------------------------------------------------------------------- words

/** What lens view reads and what it says about it. */
export interface LensCard {
  readonly lines: readonly { readonly label: string; readonly text: string }[];
  readonly label: string;
  readonly title: string;
  readonly where: string | null;
  readonly points: readonly { readonly id: string; readonly text: string }[];
  readonly direction: string | null;
}

/** The type size for the words: one size, a little smaller as a card gets long, so a normal card needs no scrolling. */
export function wordsSize(lines: readonly { readonly text: string }[]): string {
  const length = lines.reduce((total, line) => total + line.text.length, 0);
  const scale = length <= 260 ? 1 : length <= 420 ? 0.88 : length <= 600 ? 0.78 : 0.7;
  return `calc(clamp(25px, 3vw, 36px) * ${scale})`;
}

// A halo in the page's own colour: it separates the words from a bright or a dark picture on
// either theme, which a black shadow would not.
const HALO: CSSProperties = {
  textShadow:
    '0 0 6px hsl(var(--background)), 0 0 12px hsl(var(--background)), 0 1px 2px hsl(var(--background)), 0 0 3px hsl(var(--background))',
};

/** The words, centred in a narrow column, large; then the card's name, points and direction small below. */
export function LensWords({ card, children }: { readonly card: LensCard; readonly children?: ReactNode }) {
  return (
    <div
      data-testid="astrid-recorder-words"
      className="mx-auto flex w-full max-w-[700px] flex-col gap-3 text-center text-foreground"
      style={HALO}
    >
      <ul className="flex flex-col gap-3 font-medium leading-[1.25]" style={{ fontSize: wordsSize(card.lines) }}>
        {card.lines.map((line) => (
          <li key={`${line.label}-${line.text}`}>{line.text}</li>
        ))}
      </ul>
      <div className="flex flex-col gap-1 text-sm text-muted-foreground">
        <p className="uppercase tracking-wide">
          {card.label}
          {card.title === '' ? '' : ` · ${card.title}`}
        </p>
        {card.where === null ? null : <p>{card.where}</p>}
        {card.points.length > 0 ? (
          <ul className="list-inside list-disc">
            {card.points.map((point) => (
              <li key={point.id}>{point.text}</li>
            ))}
          </ul>
        ) : null}
        {card.direction === null ? null : <p className="leading-snug">{card.direction}</p>}
        {children}
      </div>
    </div>
  );
}

// -------------------------------------------------------------------- picture

const BEHIND_HEIGHT = 'clamp(182px, 20vw, 260px)';
const FRONT_WIDTH = 'calc(60vh * 16 / 9)';
const FADE =
  'linear-gradient(to bottom, #000 79%, transparent), linear-gradient(to right, transparent, #000 11%, #000 89%, transparent)';

function behindStyle(visibility: number): CSSProperties {
  return {
    height: BEHIND_HEIGHT,
    width: `min(100%, calc(${BEHIND_HEIGHT} * 16 / 9))`,
    opacity: visibility / 100,
    maskImage: FADE,
    WebkitMaskImage: FADE,
    maskComposite: 'intersect',
    WebkitMaskComposite: 'source-in',
  };
}

const FRONT_STYLE: CSSProperties = {
  width: `min(100%, ${FRONT_WIDTH})`,
  aspectRatio: '16 / 9',
  opacity: 1,
};

/** Held this long, a press is a look at the picture and not a click to keep it in front. */
const HOLD_MS = 350;

/**
 * The stage in lens view: the words at the top of a reading area, the person's own picture
 * behind them, and the stage's controls in the bar at the bottom.
 *
 * The picture is one element that is only restyled, so it plays on without a break whether it
 * is behind the words or in front of them. It takes no room: the words are where they would be
 * without it.
 */
export function LensStage({
  engine,
  cardKey,
  label,
  testId,
  areaRef,
  onKeyDown,
  bar,
  children,
}: {
  /** The engine whose preview is drawn behind the words; none for voice only, or no camera yet. */
  readonly engine: RecorderEngine | null;
  /** Changes with the card on screen: moving to another card puts the picture back. */
  readonly cardKey: string;
  readonly label: string;
  readonly testId: string;
  readonly areaRef: RefObject<HTMLDivElement | null>;
  readonly onKeyDown?: (event: KeyboardEvent<HTMLDivElement>) => void;
  /** Status and buttons for the bottom bar, ahead of the picture's own. */
  readonly bar: ReactNode | null;
  /** What goes in the reading area: the words, and whatever follows them. */
  readonly children: ReactNode;
}) {
  const lens = useLens();
  const [peek, setPeek] = useState(false);
  const [pinned, setPinned] = useState(false);
  const picture = engine !== null;

  // The words of another card are a new reading: the picture goes back behind them.
  useEffect(() => {
    setPinned(false);
  }, [cardKey]);

  // The keyboard is on the reading from the first moment, so the keys work at once.
  useEffect(() => {
    areaRef.current?.focus({ preventScroll: true });
  }, [areaRef]);

  // The picture is gone (the camera went off), so nothing is held.
  useEffect(() => {
    if (!picture) {
      setPeek(false);
      setPinned(false);
    }
  }, [picture]);

  const front = picture && (peek || pinned);
  return (
    <div className="relative flex min-h-0 flex-1 flex-col" data-testid={testId} data-size="lens" onKeyDown={onKeyDown}>
      <div className="relative isolate flex min-h-0 flex-1 flex-col">
        {engine === null ? null : (
          <div
            data-testid="astrid-recorder-lens-picture"
            data-front={front ? 'true' : undefined}
            className={`pointer-events-none absolute inset-x-0 top-0 flex justify-center ${front ? 'z-30' : '-z-10'}`}
          >
            <LivePreview
              engine={engine}
              label="Your camera, mirrored"
              className={`bg-transparent object-cover object-top ${front ? 'rounded-md border border-border shadow-lg' : ''}`}
              style={front ? FRONT_STYLE : behindStyle(lens.visibility)}
            />
          </div>
        )}
        <div
          ref={areaRef}
          role="group"
          aria-label={label}
          tabIndex={0}
          data-autofocus="true"
          className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-4 pb-3 pt-2 focus:outline-none focus-visible:outline-none"
        >
          {children}
        </div>
      </div>
      {bar === null ? null : (
        <InLensBar order={1} className="flex flex-wrap items-center gap-x-4 gap-y-2">
          {bar}
        </InLensBar>
      )}
      {picture ? (
        <InLensBar order={2} className="flex items-center gap-3">
          <PictureControls
            visibility={lens.visibility}
            onVisibility={lens.setVisibility}
            pinned={pinned}
            onPeek={setPeek}
            onPin={() => setPinned((now) => !now)}
          />
        </InLensBar>
      ) : null}
    </div>
  );
}

/**
 * Show me, and how visible the picture is. Show me brings the picture to the front for as long
 * as the pointer is on it or a key on it is held down; a touch holds. A click keeps it there and
 * a second click puts it back. A press with a mouse or a finger never moves the keyboard to
 * the button, so the arrows and Space still change card.
 */
function PictureControls({
  visibility,
  onVisibility,
  pinned,
  onPeek,
  onPin,
}: {
  readonly visibility: number;
  readonly onVisibility: (visibility: number) => void;
  readonly pinned: boolean;
  readonly onPeek: (peek: boolean) => void;
  readonly onPin: () => void;
}) {
  const heldFrom = useRef<number | null>(null);
  const noClickUntil = useRef(0);

  function release(): void {
    const held = heldFrom.current === null ? 0 : Date.now() - heldFrom.current;
    heldFrom.current = null;
    onPeek(false);
    // A long hold was a look; the click that follows its release must not also pin.
    if (held >= HOLD_MS) noClickUntil.current = Date.now() + 100;
  }

  return (
    <>
      <button
        type="button"
        className={`rounded-sm border px-3 py-1.5 text-sm text-foreground hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring ${pinned ? 'border-primary bg-accent' : 'border-border'}`}
        aria-pressed={pinned}
        title="Bring your picture to the front. Hover or hold to look; click to keep it there."
        onPointerEnter={() => onPeek(true)}
        onPointerLeave={() => {
          heldFrom.current = null;
          onPeek(false);
        }}
        onPointerCancel={() => {
          heldFrom.current = null;
          onPeek(false);
        }}
        onPointerDown={(event) => {
          heldFrom.current = Date.now();
          if (event.pointerType === 'touch') onPeek(true);
        }}
        onPointerUp={(event) => {
          if (event.pointerType === 'touch') release();
          else heldFrom.current = null;
        }}
        onMouseDown={(event) => event.preventDefault()}
        onKeyDown={(event) => {
          if ((event.key === ' ' || event.key === 'Enter') && !event.repeat) {
            heldFrom.current = Date.now();
            onPeek(true);
          }
        }}
        onKeyUp={(event) => {
          if (event.key === ' ' || event.key === 'Enter') release();
        }}
        onBlur={() => {
          heldFrom.current = null;
          onPeek(false);
        }}
        onClick={() => {
          if (Date.now() < noClickUntil.current) return;
          onPin();
        }}
      >
        Show me
      </button>
      <label className="flex items-center gap-1.5 text-xs text-muted-foreground">
        Picture
        <input
          type="range"
          min={0}
          max={100}
          step={5}
          value={visibility}
          aria-label="How visible your picture is"
          aria-valuetext={`${visibility}%`}
          className="w-24 accent-primary"
          onChange={(event) => onVisibility(Number(event.target.value))}
        />
      </label>
    </>
  );
}
