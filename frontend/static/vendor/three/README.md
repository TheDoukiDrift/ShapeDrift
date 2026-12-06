# Three.js

Version 0.184.0 from the npm package `three`, under the included MIT license.
The WebGL and core builds are unmodified. `STLLoader.js` and `OrbitControls.js`
import the local module instead of the bare package name so this works with
no bundler, import map or CDN.
