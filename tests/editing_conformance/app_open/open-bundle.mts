// Preliminary direct parser/provider/loader probe. Input is a saved provider seed.
import './node-guard.cjs';
import { readFileSync } from 'node:fs';
import { parseShotComposition } from '@/tools/video-editor/data/shotComposition.ts';
import { parseTimelineBundle } from '@/tools/video-editor/data/typed/timelineBundle.ts';
import { InMemoryDataProvider } from '@/tools/video-editor/testing/InMemoryDataProvider.ts';
import { loadTimelineJsonFromProvider } from '@/tools/video-editor/lib/timeline-data.ts';
async function main() {
  const seed = JSON.parse(readFileSync(process.argv[2], 'utf8'));
  const bundle = seed.bundle === null ? null : parseTimelineBundle(seed.bundle);
  if (seed.composition !== undefined) parseShotComposition(seed.composition);
  const provider = new InMemoryDataProvider({fixture: {...seed, bundle}});
  const loaded = await loadTimelineJsonFromProvider(provider, 'fixture');
  process.stdout.write(JSON.stringify(loaded) + '\n');
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
