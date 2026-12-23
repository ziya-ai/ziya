/**
 * orbitCamera: with no view.altitude the camera frames every drawn object,
 * whole orbits included, and the orbit_views recipes rely on that.
 *
 * The oracle is an explicit pinhole projection, not the inequality
 * fitCameraAltitude solves: a camera (1 + alt) globe radii over lat/lng
 * looking at the centre, world up +Y as three.js lookAt builds it, 50 deg
 * vertical field of view (three's PerspectiveCamera default, which globe.gl
 * keeps), points mapped with three-globe's polar2Cartesian.
 *
 * Measured before the fix: the GEO/MEO/HEO recipe at its altitude 11 left 86
 * of 3450 drawn points (the Molniya orbit) out of frame, and the old auto-fit,
 * (farthestAlt + 1) * 1.6 = 10.6 from the satellites' current positions only,
 * would have cropped it too.
 */
import * as fs from 'fs';
import * as path from 'path';
import { buildOrbitScene, initialTime, prepareCells, prepareSatellites, OrbitScene, OrbitSpec } from '../orbitMath';
import { fitCameraAltitude, ORBIT_MAX_CAM_ALT } from '../orbitCamera';

type V = [number, number, number];
const sub = (a: V, b: V): V => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
const dot = (a: V, b: V) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
const cross = (a: V, b: V): V => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const unit = (a: V): V => { const n = Math.hypot(...a); return [a[0] / n, a[1] / n, a[2] / n]; };
const cart = (lat: number, lng: number, alt: number): V => {
  const phi = ((90 - lat) * Math.PI) / 180;
  const theta = ((90 - lng) * Math.PI) / 180;
  const r = 1 + alt;
  return [r * Math.sin(phi) * Math.cos(theta), r * Math.cos(phi), r * Math.sin(phi) * Math.sin(theta)];
};
const ASPECT = 800 / 520;

/** Drawn points (labels and every path point) a camera leaves out of frame. */
function outside(scene: OrbitScene, lat: number, lng: number, alt: number, aspect = ASPECT): string[] {
  const c = cart(lat, lng, alt);
  const f = unit([-c[0], -c[1], -c[2]]);
  const r = unit(cross(f, [0, 1, 0]));
  const u = cross(r, f);
  const tv = Math.tan((50 * Math.PI) / 360);
  const pts = [
    ...scene.labels.map((l) => ({ lat: l.lat, lng: l.lng, alt: l.alt, name: `${l.kind}:${l.name}` })),
    ...scene.paths.flatMap((p) => p.points.map((q) => ({ ...q, name: `${p.kind}:${p.name}` }))),
  ];
  return pts.filter((p) => {
    const v = sub(cart(p.lat, p.lng, p.alt), c);
    const z = dot(v, f);
    return z <= 0 || Math.abs(dot(v, r) / (z * tv * aspect)) > 1 || Math.abs(dot(v, u) / (z * tv)) > 1;
  }).map((p) => p.name);
}

function recipes(): any[] {
  const src = fs.readFileSync(path.resolve(__dirname, '../../../../../app/data/built_in_skills.py'), 'utf8');
  const out: any[] = [];
  const open = "chr(96) * 3 + 'orbit\\n'";
  let i = src.indexOf(open);
  while (i >= 0) {
    const end = src.indexOf('+ chr(96) * 3', i + open.length);
    const text = Array.from(src.slice(i + open.length, end).matchAll(/'((?:[^'\\]|\\.)*)'/g)).map((m) => m[1])
      .join('').replace(/\\n/g, '\n').replace(/\\'/g, "'").replace(/\\\\/g, '\\');
    out.push(JSON.parse(text));
    i = src.indexOf(open, end);
  }
  return out;
}

function sceneOf(spec: OrbitSpec): OrbitScene {
  const prepared = prepareSatellites(spec);
  return buildOrbitScene(spec, prepared, initialTime(spec, prepared), undefined, prepareCells(spec));
}
const viewOf = (spec: any, scene: OrbitScene) => ({
  lat: spec.view?.lat ?? scene.center.lat,
  lng: spec.view?.lon ?? spec.view?.lng ?? scene.center.lng,
});
const molniya = () => recipes().find((s) => /Molniya/.test(s.title));

describe('fitCameraAltitude', () => {
  it('reads all eight orbit_views recipes', () => {
    expect(recipes()).toHaveLength(8);
  });

  it('frames every drawn object of each recipe that leaves the altitude to the fit', () => {
    const fitted = recipes().filter((s) => s.view?.altitude === undefined);
    // The GEO/MEO/HEO, crosslink and Seattle-London recipes, and the ISS pass.
    expect(fitted.map((s) => s.title)).toEqual(expect.arrayContaining([
      'GEO slot, a GPS-shell orbit and a Molniya orbit',
      'Downlink, relay crosslink, backhaul',
      'Seattle to London: fibre against a GEO relay',
    ]));
    for (const spec of fitted) {
      const scene = sceneOf(spec);
      const { lat, lng } = viewOf(spec, scene);
      for (const aspect of [1, ASPECT, 2.5]) {
        const alt = fitCameraAltitude(scene, lat, lng, { aspect, minAltitude: 2.2 });
        expect({ title: spec.title, aspect, out: outside(scene, lat, lng, alt, aspect) })
          .toEqual({ title: spec.title, aspect, out: [] });
      }
    }
  });

  it('the altitude the Molniya recipe used to give crops its orbit; the fit does not', () => {
    const spec = molniya();
    expect(spec.view.altitude).toBeUndefined();
    const scene = sceneOf(spec);
    // The oracle does catch cropping: altitude 11 loses the top of the Molniya orbit.
    expect(new Set(outside(scene, 25, -165, 11))).toEqual(new Set(['orbit:HEO']));
    const alt = fitCameraAltitude(scene, 25, -165, { aspect: ASPECT, minAltitude: 2.2 });
    expect(alt).toBeGreaterThan(11);
    expect(alt).toBeLessThan(25);
    expect(outside(scene, 25, -165, alt)).toEqual([]);
  });

  it('is tight: with no margin a camera 3% closer than the fit crops', () => {
    const scene = sceneOf(molniya());
    const alt = fitCameraAltitude(scene, 25, -165, { aspect: ASPECT, fill: 1 });
    expect(outside(scene, 25, -165, alt + 1e-6)).toEqual([]);
    expect(outside(scene, 25, -165, (alt + 1) * 0.97 - 1).length).toBeGreaterThan(0);
  });

  it('keeps the default floor for a low-orbit scene and the controls cap for the Moon', () => {
    const iss = recipes().find((s) => /ISS pass/.test(s.title));
    const issScene = sceneOf(iss);
    const v = viewOf(iss, issScene);
    expect(fitCameraAltitude(issScene, v.lat, v.lng, { aspect: ASPECT, minAltitude: 2.2 })).toBe(2.2);
    const moon = recipes().find((s) => s.bodies?.moon);
    expect(fitCameraAltitude(sceneOf(moon), 20, -26, { aspect: ASPECT })).toBe(ORBIT_MAX_CAM_ALT);
  });

  it('gives a finite altitude looking straight down a pole', () => {
    const alt = fitCameraAltitude(sceneOf(molniya()), 90, 0, { aspect: ASPECT });
    expect(Number.isFinite(alt)).toBe(true);
    expect(alt).toBeGreaterThan(2);
  });
});
