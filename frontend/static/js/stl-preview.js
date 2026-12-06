import {
  Color, DirectionalLight, GridHelper, HemisphereLight, Mesh, MeshStandardMaterial,
  PerspectiveCamera, Scene, Vector3, WebGLRenderer,
} from '../vendor/three/three.module.min.js';
import { OrbitControls } from '../vendor/three/OrbitControls.js';
import { STLLoader } from '../vendor/three/STLLoader.js';

export function initPreview(form) {
  const file = form.querySelector('#file');
  const scale = form.querySelector('#scale_percent');
  const viewport = form.querySelector('#stl-preview');
  const status = form.querySelector('#stl-preview-status');
  const size = form.querySelector('#stl-preview-size');
  const buttons = form.querySelector('#stl-preview-controls');
  const reset = form.querySelector('#stl-preview-reset');
  const bed = Number(viewport.dataset.bed);
  const format = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
  let version = 0;
  let renderer, scene, camera, controls, grid, material, mesh, originalSize;
  const observer = new ResizeObserver(resize);

  function draw() {
    renderer.render(scene, camera);
  }

  function resize() {
    if (!renderer || !viewport.clientWidth || !viewport.clientHeight) return;
    camera.aspect = viewport.clientWidth / viewport.clientHeight;
    camera.updateProjectionMatrix();
    renderer.setSize(viewport.clientWidth, viewport.clientHeight, false);
    draw();
  }

  function initialize() {
    const dark = document.documentElement.dataset.theme === 'dark';
    renderer = new WebGLRenderer({ antialias: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    renderer.domElement.style.cssText = 'display:block;width:100%;height:100%';
    viewport.append(renderer.domElement);
    scene = new Scene();
    scene.background = new Color(dark ? '#25262a' : '#e3e4de');
    camera = new PerspectiveCamera(38, 1, 0.1, 100000);
    camera.up.set(0, 0, 1);
    controls = new OrbitControls(camera, renderer.domElement);
    controls.enablePan = false;
    controls.addEventListener('change', draw);
    grid = new GridHelper(bed, 10, 0x718a9e, dark ? 0x505966 : 0x9ba7ae);
    grid.rotation.x = Math.PI / 2;
    grid.position.z = -0.02;
    const light = new DirectionalLight(0xffead5, 2.2);
    light.position.set(1, -2, 4);
    scene.add(grid, light, new HemisphereLight(0xe4eeff, 0x6a5245, 2));
    material = new MeshStandardMaterial({ color: 0xbc7b6f, roughness: 0.72 });
    observer.observe(viewport);
  }

  function resetView() {
    const height = originalSize.z * mesh.scale.z;
    const halfAngle = Math.atan(
      Math.tan(camera.fov * Math.PI / 360) * Math.min(1, camera.aspect),
    );
    const span = Math.max(bed, originalSize.length() * mesh.scale.z);
    const distance = span * 0.72 / Math.sin(halfAngle);
    controls.target.set(0, 0, height / 2);
    camera.position.copy(controls.target).add(
      new Vector3(1, -1.5, 1).setLength(distance),
    );
    controls.minDistance = Math.max(0.5, span / 14);
    controls.maxDistance = distance * 3;
    controls.update();
    draw();
  }

  function updateScale(reframe = false) {
    if (!originalSize) return;
    if (!scale.validity.valid) {
      size.textContent = 'Укажи допустимый целый процент масштаба.';
      return;
    }
    const factor = scale.valueAsNumber / 100;
    const dimensions = originalSize.clone().multiplyScalar(factor).toArray();
    const overflow = dimensions.some(value => value > bed);
    size.textContent = `${dimensions.map(value => format.format(value)).join(' × ')} мм`
      + (overflow ? ` — больше области печати ${bed} × ${bed} × ${bed} мм.` : '');
    if (!mesh) return;
    mesh.scale.setScalar(factor);
    material.color.set(overflow ? '#b54e4e' : '#bc7b6f');
    if (reframe) resetView(); else draw();
  }

  function disposeMesh() {
    if (!mesh) return;
    mesh.geometry.dispose();
    scene.remove(mesh);
    mesh = undefined;
  }

  async function load() {
    const pending = ++version;
    disposeMesh();
    originalSize = undefined;
    viewport.hidden = buttons.hidden = true;
    size.textContent = '';
    const model = file.files[0];
    if (!model) {
      status.textContent = 'Выберите STL для просмотра без загрузки на сервер.';
      return;
    }
    if (!model.size || model.size > Number(viewport.dataset.maxBytes)) {
      status.textContent = 'Файл пуст или превышает предел размера.';
      return;
    }
    status.textContent = 'Читаем STL…';
    let geometry;
    try {
      const buffer = await model.arrayBuffer();
      if (pending !== version || !form.isConnected) return;
      const reader = new DataView(buffer);
      const binary = reader.byteLength >= 84
        && reader.byteLength === 84 + reader.getUint32(80, true) * 50;
      // Не отдаём загрузчику битый binary STL с непроверенным числом треугольников.
      const ascii = Array.from({ length: 5 }, (_, i) => i).some(i =>
        new TextDecoder().decode(buffer.slice(i, i + 5)) === 'solid');
      if (!binary && (reader.byteLength < 84 || !ascii)) throw new Error('Invalid STL');
      geometry = new STLLoader().parse(buffer);
      geometry.computeBoundingBox();
      const { min, max } = geometry.boundingBox;
      const dimensions = geometry.boundingBox.getSize(new Vector3());
      if (!geometry.getAttribute('position').count
          || dimensions.toArray().some(value => !Number.isFinite(value))
          || !dimensions.length()) throw new Error('Invalid geometry');
      originalSize = dimensions;
      geometry.translate(-(min.x + max.x) / 2, -(min.y + max.y) / 2, -min.z);
      if (!renderer) initialize();
      mesh = new Mesh(geometry, material);
      scene.add(mesh);
      viewport.hidden = buttons.hidden = false;
      resize();
      status.textContent = 'Модель открыта локально. Сетка — стол печати.';
      updateScale(true);
    } catch {
      if (mesh) disposeMesh(); else geometry?.dispose();
      status.textContent = originalSize
        ? '3D-превью недоступно. Рассчитать модель всё равно можно.'
        : 'Не удалось прочитать модель для 3D-превью.';
      updateScale();
    }
  }

  file.addEventListener('change', load);
  scale.addEventListener('input', () => updateScale());
  reset.addEventListener('click', resetView);
  form.addEventListener('reset', () => queueMicrotask(load));
  form.addEventListener('htmx:beforeCleanupElement', event => {
    if (event.target !== form) return;
    ++version;
    observer.disconnect();
    disposeMesh();
    controls?.dispose();
    grid?.geometry.dispose();
    grid?.material.dispose();
    material?.dispose();
    renderer?.dispose();
    renderer?.forceContextLoss();
  });
  if (file.files.length) load();
}
