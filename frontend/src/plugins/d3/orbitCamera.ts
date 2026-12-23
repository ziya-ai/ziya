/**
 * Camera framing for the orbit globe.
 *
 * globe.gl puts the camera (1 + altitude) globe radii from the Earth's
 * centre, looking at the centre (three-globe polar2Cartesian, pointOfView),
 * through a three.js PerspectiveCamera at its default 50 deg vertical field
 * of view.  At altitude 11 that shows only about +-5.6 Earth radii at the
 * Earth's depth, so a Molniya apogee 7.3 radii from the centre is out of
 * frame: the altitude a scene needs depends on the field of view, the
 * aspect and the view direction, not only on how far out the objects are.
 */
import type { OrbitScene } from './orbitMath';

/** three.js PerspectiveCamera's default; globe.gl does not change it. */
export const ORBIT_CAMERA_FOV_DEG = 50;
/** globe.gl's controls stop at 100 globe radii from the centre. */
export const ORBIT_MAX_CAM_ALT = 99;
/** Fraction of the half-frame an object may reach, leaving room for its label. */
export const ORBIT_FRAME_FILL = 0.9;

type Vec = [number, number, number];

const dot = (a: Vec, b: Vec) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const cross = (a: Vec, b: Vec): Vec => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** A geographic point in globe.gl's scene axes, in globe radii (three-globe polar2Cartesian). */
export function orbitCartesian(lat: number, lng: number, alt: number): Vec {
  const phi = ((90 - lat) * Math.PI) / 180;
  const theta = ((90 - lng) * Math.PI) / 180;
  const r = 1 + alt;
  return [r * Math.sin(phi) * Math.cos(theta), r * Math.cos(phi), r * Math.sin(phi) * Math.sin(theta)];
}

/** Every drawn position of a scene: labels, every point of every path (whole
 * orbits, not only where the satellites are now) and bodies with their radius. */
export function sceneExtentPoints(scene: Pick<OrbitScene, 'labels' | 'paths' | 'bodies'>): { p: Vec; r: number }[] {
  const out: { p: Vec; r: number }[] = [];
  (scene.labels || []).forEach((l) => out.push({ p: orbitCartesian(l.lat, l.lng, l.alt), r: 0 }));
  (scene.paths || []).forEach((path) => path.points.forEach((q) => out.push({ p: orbitCartesian(q.lat, q.lng, q.alt), r: 0 })));
  (scene.bodies || []).forEach((b) => out.push({ p: orbitCartesian(b.lat, b.lng, b.alt), r: Math.max(0, b.radius || 0) }));
  return out.filter((x) => x.p.every(Number.isFinite));
}

export interface OrbitFitOptions {
  /** Canvas width / height. */
  aspect?: number;
  fovDeg?: number;
  fill?: number;
  minAltitude?: number;
  maxAltitude?: number;
}

/**
 * The smallest camera altitude (globe radii above the surface) at which a
 * camera over (lat, lng), looking at the Earth's centre, has every drawn
 * object of the scene in frame.  With c the unit view direction and u, r the
 * camera's up and right axes, a point q at camera distance D is in frame when
 *   |q.u| <= tv (D - q.c)   and   |q.r| <= th (D - q.c),
 * tv and th being the tangents of the half field of view (scaled by fill),
 * so D is the largest q.c + max(|q.u| / tv, |q.r| / th) over the points.
 */
export function fitCameraAltitude(
  scene: Pick<OrbitScene, 'labels' | 'paths' | 'bodies'>,
  lat: number,
  lng: number,
  opts: OrbitFitOptions = {},
): number {
  const minAlt = Number.isFinite(opts.minAltitude) ? (opts.minAltitude as number) : 0;
  const maxAlt = Number.isFinite(opts.maxAltitude) ? (opts.maxAltitude as number) : ORBIT_MAX_CAM_ALT;
  const aspect = opts.aspect && Number.isFinite(opts.aspect) && opts.aspect > 0 ? opts.aspect : 1;
  const fill = clamp(Number.isFinite(opts.fill) ? (opts.fill as number) : ORBIT_FRAME_FILL, 0.1, 1);
  const fov = Number.isFinite(opts.fovDeg) && (opts.fovDeg as number) > 0 ? (opts.fovDeg as number) : ORBIT_CAMERA_FOV_DEG;
  const tv = Math.tan((fov * Math.PI) / 360) * fill;
  const th = tv * aspect;
  const c = orbitCartesian(Number.isFinite(lat) ? lat : 0, Number.isFinite(lng) ? lng : 0, 0);
  const f: Vec = [-c[0], -c[1], -c[2]];
  // Camera axes as three.js lookAt builds them, world up +Y.  Looking straight
  // down a pole that is degenerate; any perpendicular pair then serves.
  let right = cross(f, [0, 1, 0]);
  const n = Math.hypot(...right);
  right = n > 1e-9 ? [right[0] / n, right[1] / n, right[2] / n] : [1, 0, 0];
  const up = cross(right, f);
  // The Earth itself: the tangent cone of a unit sphere.
  const t = Math.min(tv, th);
  let D = Math.sqrt(1 + t * t) / t;
  sceneExtentPoints(scene).forEach(({ p, r }) => {
    const need = dot(p, c) + r + Math.max((Math.abs(dot(p, up)) + r) / tv, (Math.abs(dot(p, right)) + r) / th);
    if (need > D) D = need;
  });
  return clamp(D - 1, minAlt, maxAlt);
}
