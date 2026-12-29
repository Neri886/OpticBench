# Third-Party Notices

OpticBench itself is licensed under the [MIT License](LICENSE).

This repository vendors the following third-party client libraries under `web/vendor/` so the desktop UI works fully offline without runtime CDN requests. Their licenses and copyright notices are reproduced in full below.

## External Engines and Commercial Catalogs (Not Bundled)

- **LensBench (`lb.exe`)** and **Ansys Zemax OpticStudio (ZOS-API)** are separate third-party tools and are **not** bundled or redistributed in this repository or in release archives. Users must obtain and license them independently from their respective providers.
- **Commercial lens catalogs (`.ZMF` / `.zmx` / `data/catalog.sqlite`)** such as Zemax `Stockcat` vendor libraries are **not** tracked in Git or redistributed in release archives. Only 7 built-in parametric axicon definitions (`OPTICBENCH_LAB`) ship in code for quick previewing.

## Runtime Dependencies (Installed Separately)

Python runtime packages listed in [requirements.txt](requirements.txt) (and optional packages such as `scipy`) are **not** vendored or redistributed in this repository or in release archives. Users install them separately via `pip` under their respective upstream open-source licenses.

## Trademark & Non-Affiliation Disclaimer

OpticBench is an independent open-source project and is **not** affiliated with, sponsored by, or endorsed by Ansys, Inc. (Zemax OpticStudio), LensBench, Thorlabs, Edmund Optics, Schott, or any other third-party software or optical component vendor. All third-party product names, file format names, and trademarks belong to their respective owners.

---

## 1. plotly.js (v2.35.2)

- **Bundled file:** `web/vendor/plotly-2.35.2.min.js`
- **Upstream:** <https://github.com/plotly/plotly.js>
- **License:** MIT License

```text
The MIT License (MIT)

Copyright (c) 2012-2024 Plotly, Inc

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

---

## 2. Tailwind CSS (Play CDN v3.4.17)

- **Bundled file:** `web/vendor/tailwindcss.js`
- **Upstream:** <https://github.com/tailwindlabs/tailwindcss>
- **License:** MIT License

```text
MIT License

Copyright (c) Tailwind Labs, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```
