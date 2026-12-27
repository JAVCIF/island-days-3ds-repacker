# Island Days 3DS Translation Repacker

[English](README.md) · [Español](README.es.md)

**Herramienta de escritorio para Windows para traducir el juego de Nintendo 3DS *Island Days* (アイランドデイズ).**
Hecha en Python y PySide6. Versión actual: **1.2**.

Parte de tu propio volcado desencriptado del juego, te deja traducir los scripts, los menús, el texto
del ejecutable, las imágenes y el opening mediante archivos Excel y PNG, y lo escribe todo como un mod
LayeredFS para emuladores basados en Azahar/Citra (la misma estructura sirve para Luma3DS en una 3DS
real). El volcado original nunca se modifica.

> Herramienta no oficial hecha por fans. Sin relación con el desarrollador ni con el distribuidor.
> **Este repositorio no incluye archivos del juego.** Necesitas tu propio volcado.
>
> Es un proyecto independiente de JAVCIF. Está escrito desde cero y no usa código de otros proyectos
> de traducción de Island Days.

---

## Funciones

### Interfaz
- En inglés y en español. El idioma sigue al del sistema automáticamente y se puede cambiar en el menú
  **Idioma** (el programa se reinicia y vuelve a abrir el proyecto actual).

### Proyecto
- Eliges el volcado `.3ds`, una carpeta de trabajo (`3DS_WORK`) y la carpeta de mods del juego
  (*Open Mods Location* en Azahar).
- Extrae la partición NCCH principal, el RomFS y el ExeFS descomprimido (`code.bin`) con `ctrtool`.
- Los proyectos se guardan y se vuelven a abrir como JSON.

### Scripts (Excel)
- Exporta los archivos enlazados `Script/script` + `Script/script_j` a `.xlsx`, con hablante, voz y
  opciones de cada línea, además de la lista de nombres.
- Al importar escribes español normal (o cualquier texto latino): el ASCII pasa a los caracteres de
  ancho completo del juego y `á é í ó ú ü ñ ¿ ¡` se asignan a huecos propios de la fuente.
- Saltos de línea: `<br>`, `[br]`, un salto real dentro de la celda o un `br` suelto en minúscula.
  Palabras como *hombre* o *Brasil* nunca se cortan.
- Paginación automática a partir de 64 caracteres visibles por página: las páginas extra se añaden al
  final del banco de texto y se insertan los `settext` + `bwait` correspondientes, así que los ID de
  texto originales nunca se mueven.
- Cada importación se reconstruye desde los scripts originales, así que volver a importar sobrescribe
  limpio. Si borras una traducción se quita su archivo del mod y el juego vuelve al original.
- Escribe a un archivo temporal y lo reemplaza de forma atómica.

### Texto del ejecutable (`code.bin`)
- Encuentra el texto que vive dentro del programa: menús, el menú de actividades del día, los avisos de
  guardar/cargar/borrar, títulos de la galería y de los finales (UTF-16 y Shift-JIS), créditos,
  descripciones de batalla y nombres de armas. **241 textos** en la versión actual del juego.
- Las referencias se buscan en tablas de datos, en las literal pools que de verdad carga una
  instrucción `LDR` y en instrucciones relativas al PC `ADD/SUB Rd, PC, #imm`.
- Si la traducción cabe se escribe en su sitio. Si es más larga se **mueve** a espacio libre (el
  relleno de página, luego los huecos que dejan otros textos movidos y el sobrante de los más cortos)
  y se actualiza cada puntero o instrucción que la usa. Las instrucciones relativas al PC se vuelven
  a codificar con un inmediato ARM válido para la nueva dirección.
- Saltos de línea (`<br>`, `[br]`, Alt+Enter) y ajuste automático de palabras: *Wrap at* (29 por
  defecto) y *Max lines* (2 por defecto) se pueden configurar.
- Al volver a exportar puede traer las traducciones de un Excel anterior (por offset y texto
  original). El `code.bin` anterior del mod se guarda como `code.bin.bak`, y nunca se importa un Excel
  sin traducciones.

### Imágenes y modelos
- Recorre todos los DARC `.arc` de `RomFS/Layout` y los CGFX de `RomFS/Model`, con vista previa.
- Importa y exporta BCLIM en L8, A8, LA4, LA8, HILO8, RGB565, RGB8, RGBA5551, RGBA4 y RGBA8, con el
  orden de canales PICA200 que usa Azahar. ETC1/ETC1A4 y las texturas CGFX (formatos `0x0`–`0xD`) se
  decodifican para vista previa y exportación.
- Exporta todo, una selección (Ctrl/Shift+clic) o archivos completos a PNG. Las exportaciones a
  carpeta mantienen la estructura `Layout/<archivo>.arc/<ruta>.png` y un manifiesto con los hashes.
- **Importa una carpeta entera de PNG** de una vez: una carpeta exportada o PNG sueltos con el nombre
  del recurso, en cualquier subcarpeta. Solo se escriben las imágenes que cambiaron de verdad, cada
  archivo una sola vez, y se conservan las ediciones anteriores del mod. Los nombres repetidos en
  varios archivos se resuelven por el nombre de la subcarpeta, y solo se pregunta lo que sigue siendo
  ambiguo.
- Los PNG de tamaño incorrecto o sin coincidencia se listan en el registro; el resto se importa igual.

### Opening (USM)
- Exporta `ID_OP.usm` (CRI Sofdec: MPEG-1 400×240 a 30 fps, audio ADX) como MP4 para editarlo, por
  ejemplo para ponerle la letra.
- Vuelve a meter el video editado en un USM que el juego reproduce: MPEG-1 con los fotogramas I en
  las mismas posiciones que el original y un slice por fila de macrobloques, el DC intra convertido
  sin pérdida a la precisión de 11 bits de Sofdec (`core/mpeg1dc.py`) y los datos de usuario de CRI
  en cada GOP.
- El escritor de USM reconstruye el original **byte por byte** a partir de sus propios streams. Por
  defecto reutiliza el audio ADX original y ajusta el video al número de fotogramas original, así que
  la sincronía no se pierde.

### Explorador de audio
- Lee las cue sheets CRI `.acb` + `.awb` y resuelve los nombres; música, voces y efectos se agrupan
  por cue sheet y se pueden buscar.
- Escuchar, exportar en el formato original o convertir a WAV (uno, una selección o todo), incluido el
  audio del opening. Es de solo lectura a propósito.

### Parche de fuente y arreglos del motor
- Aplica a `common.arc` la fuente en español (glifos proporcionales y letras con tilde) y el campo de
  nombre más largo. Conserva las ediciones de imagen que ya tuviera `common.arc` en el mod.
- Arregla el historial del juego con nombres largos: el historial copia cada nombre en un hueco de 12
  bytes de la pila, así que un nombre como `Ｍａｋｏｔｏ` pisaba registros guardados. Se agranda el
  marco de pila de esa función en `code.bin` (tres instrucciones, que se comprueban antes de
  parchear). Se aplica junto con el parche de fuente y en cada importación del texto del ejecutable.
- Los parches solo se aplican sobre la versión del juego probada (se comprueba por SHA-256 o por las
  instrucciones originales).

---

## Salida del mod

```text
<carpeta del mod>\
├── romfs\
│   ├── Layout\        common.arc y los archivos de imágenes editados
│   ├── Script\        script\ y script_j\
│   └── sound\         ID_OP.usm (si lo editaste)
└── exefs\
    └── code.bin
```

En Azahar, elige la carpeta que abre *Open Mods Location* para el juego. En una 3DS real con Luma3DS,
la misma carpeta `romfs` va en `luma/titles/0004000000120800/` y `code.bin` junto a ella.

---

## Ejecutar y compilar (Windows)

Requisitos: Python 3.11 o más reciente (64 bits).

Archivos que no están en el repositorio y van en `resources/` (ver `resources/README.txt`):
- `ctrtool.exe` (Windows x64, CTRTool 1.3.x) de [Project_CTR](https://github.com/3DSGuy/Project_CTR).
- `common_patched.arc`, el archivo de fuente parcheado. Contiene datos del juego, así que se distribuye
  aparte y nunca se sube al repositorio.

```text
run_source.bat     ejecutar desde el código
build.bat          compilar dist\IslandDays3DSRepacker.exe (PyInstaller)
run_tests.bat      correr las pruebas
```

Las pruebas que necesitan datos del juego se saltan solas si faltan los archivos. Las pruebas contra
el juego real se activan con `ISLAND_DAYS_EXEFS` (carpeta con `code.bin` y `exheader.bin`) o
`ISLAND_DAYS_USM` (un `ID_OP.usm` original).

---

## Licencia

[MIT](LICENSE) © 2026 JAVCIF. Los componentes de terceros están en [THIRD_PARTY.md](THIRD_PARTY.md).
*Island Days* y sus recursos pertenecen a sus respectivos dueños.
