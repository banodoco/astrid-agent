// Wraps a built world entry so its bundle is stored gzip+base64 (about 3x smaller).
// The bootstrap inflates the bundle with the browser's DecompressionStream, injects it as an
// inline <script> (allowed by the host CSP 'unsafe-inline') and forwards the scene interface.
// The bootstrap is the same one used by the compress-world tool; the scene contract is unchanged.
import { gzipSync } from 'node:zlib';

export function compressEntry(html) {
  const match = html.match(/<script>([\s\S]*)<\/script>\s*<\/body>/);
  if (!match) throw Error('--compress: no inline <script> before </body>');
  const b64 = gzipSync(Buffer.from(match[1], 'utf8'), { level: 9 }).toString('base64');
  const boot = `(()=>{const B="${b64}";let real=null;const boot={explore:{start:{position:[0,1,5],target:[0,1,0]}},shots:[],events:[],
async initialize(){if(real)return real.initialize();const b=Uint8Array.from(atob(B),c=>c.charCodeAt(0));
const text=await new Response(new Blob([b]).stream().pipeThrough(new DecompressionStream('gzip'))).text();
const s=document.createElement('script');s.textContent=text;document.body.appendChild(s);
real=window.astridScene;if(!real||real===boot)throw new Error('world bundle did not define astridScene');
window.astridScene=boot;boot.explore=real.explore;boot.shots=real.shots;boot.events=real.events;return real.initialize();},
render(f){if(!real)throw new Error('World is not initialized');return real.render(f);},
dispose(){if(real)real.dispose();}};window.astridScene=boot;})();`;
  return html.slice(0, match.index) + '<script>' + boot + '</script>\n</body>' + html.slice(match.index + match[0].length).replace(/^\s*<\/body>/, '');
}
