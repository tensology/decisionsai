# Registro de cambios de DecisionsAI

## ¿Qué es DecisionsAI?

DecisionsAI es un centro de mando gratuito, de código abierto y con prioridad local para tus herramientas de IA, agentes de programación y trabajo de escritorio. Contrólalo por voz desde tu escritorio o en directo desde tu teléfono.

**Habla y mira**: Habla con tu asistente flotante de escritorio, dicta en cualquier app o activa Basejump Live para tener un copiloto de pantalla en tiempo real con OCR local y superposiciones de alto contraste.

**Construye y entrega**: Planifica proyectos, gestiona tickets y tableros, ejecuta tus agentes de programación en paralelo con memoria local compartida y revisiones de diferencias, o edita vídeo con IA a 60 fps en Cutroom.

**Controla desde cualquier lugar**: Vincula Telegram para ver y controlar tu escritorio en directo mediante WebRTC, aprueba acciones sensibles en línea y dirige ejecuciones de código activas desde tu teléfono.

### Primeros pasos

- [Instala DecisionsAI](https://github.com/tensology/decisionsai#install) y abre el Oracle flotante, Agentes o Desarrollo.
- Conecta modelos locales, proveedores en la nube o herramientas de programación en **Configuración**.
- Mantén `Option + Command` en macOS para hablar con DecisionsAI, o `Control + Command` para dictar en cualquier app.
- Vincula Telegram en **Configuración -> Avanzado** y luego envía `remote` a tu bot para el control móvil en directo.

## [2.10.1] - 2026-12-23

### Nuevas funciones
- **Basejump Live (copiloto de pantalla y voz en tiempo real)**: Activa Basejump Live desde el menú del Oracle para tener un copiloto que ve tu pantalla y habla contigo en directo. El OCR en el dispositivo con el Apple Neural Engine lee el texto de la pantalla en menos de 5 ms, junto con la selección por Accesibilidad de macOS y verificación previa al clic.
- **Cursor de anillo verde en segundo plano, superposiciones y enrutamiento de voz en vivo**: Basejump Live usa su propio cursor de anillo verde sin acaparar tu ratón, dibuja superposiciones de alto contraste y diagramas Mermaid en vivo, descarta fotogramas inactivos para ahorrar costes, gestiona reflejos de voz locales, te permite cambiar voces en caliente y dice un resumen de tiempo y coste al detenerse.
- **Compatibilidad con varios idiomas (inglés, español, francés y árabe con RTL)**: Se añadió internacionalización en DecisionsAI (interfaz web, indicaciones de agentes y reconocimiento de voz), la app Remote y el sitio web, incluido el diseño de derecha a izquierda para árabe y el cambio configurable del lado de los controles de Remote (`left`/`right`).
- **Clasificación de LLM en vivo, gráficos de coste frente a calidad y catálogo de Kie.ai**: Se mejoró la clasificación con gráficos de Pareto de coste frente a calidad, 4 gráficos comparativos en vivo, guías de mejor opción por caso de uso y valores predeterminados más inteligentes (Parakeet v3 para voz, modelos con visión para el uso del ordenador). Obtiene dinámicamente los 272 modelos de Kie.ai conectados a las herramientas de imagen y vídeo.
- **Iniciativa más inteligente e investigación silenciosa en segundo plano**: Se añadieron investigación silenciosa en segundo plano y avisos de llegada en Configuración -> Iniciativa, se movió el feed del asistente debajo de las comprobaciones de seguridad y se añadieron retenciones de tickets del escáner de trabajo para que los elementos entrantes esperen revisión.
- **Pestaña unificada de servidores MCP y configuración estandarizada**: Los servidores MCP tienen ahora su propia pestaña, se limpiaron los proveedores externos y las herramientas de agentes, y se estandarizaron los modales de Configuración, MCP y descarga de Ollama con la biblioteca compartida `DecisionsUI`.
- **Introducción de inicio combinada con preferencia para omitirla**: Se unieron las introducciones de Tensology y DecisionsAI en un solo clip de inicio con un botón de cierre al pasar el cursor que pregunta si quieres seguir viéndola la próxima vez y guarda tu elección.

### Correcciones
- **Aislamiento de proveedores y modelos en Configuración -> LLM**: Se corrigió que las listas de modelos se mezclaran entre proveedores, se añadieron metadatos precisos de modalidad y precios en OpenAI, Anthropic, Groq, NVIDIA, Kilo y Gemini, se condicionaron las herramientas multimedia de Kie.ai a una clave activa y se evitó que la actualización de ajustes de herramientas cambiara el agente activo.
- **Voz completa en Telegram y recarga remota**: Se corrigió la integridad de las respuestas de voz de Telegram y se añadió una recarga en vivo fiable para la app Remote.
- **Fallo al capturar varios monitores**: Se corrigió un fallo de inicialización de Qt fuera del hilo principal durante la captura de varias pantallas (`capture_all_screens`).
- **Parpadeo al mostrar Calendario y rutas sin chat**: Se eliminó el parpadeo del compositor de hilos en el primer renderizado al abrir Calendario y otras vistas de Desarrollo sin chat.
- **Proveedores externos y logotipos**: Se corrigió el manejo de la clave de API de Kilo y los logotipos de Groq y Grok Build en Configuración.

## [2.10.0] - 2026-12-16

### Nuevas funciones
- **Instalación más ligera y reconocimiento de voz local integrado**: La instalación predeterminada se redujo a los paquetes esenciales, con paquetes opcionales que se descargan bajo demanda. Se añadió reconocimiento de voz local sin clave de API (Parakeet, Canary y Whisper) que funciona de forma privada en tu equipo.
- **Configuración guiada del primer uso y diagnósticos de estado**: Se añadió un flujo de incorporación de 4 pasos que detecta automáticamente las herramientas locales y recomienda modelos gratuitos de Ollama listos para usar. Se añadió `python -m distr.core.doctor` para verificar voz, modelos, permisos y memoria sin exponer claves.
- **Respuesta de voz más rápida y manejo del ruido**: Los comandos de voz habituales reaccionan al instante sin esperar a la nube. El filtrado de ruido de fondo gestiona el ruido constante de la habitación, la transcripción comienza durante las pausas y el pulsar para hablar calienta tu modelo con antelación.
- **Seguridad de escritorio, enmascarado de privacidad y parada instantánea**: Se añadieron comprobaciones de seguridad por capas antes de acciones sensibles, enmascarado automático de ventanas privadas durante la captura de pantalla y un interruptor de emergencia con doble Escape para detener de inmediato cualquier ejecución de escritorio.
- **Mejora del estudio de vídeo Cutroom**: Se reconstruyó Cutroom para edición de línea de tiempo a 60 fps con atajos `J`/`K`/`L`, formas de onda, locuciones, transcripción automática, exportación WYSIWYG con subtítulos y equilibrio de sonoridad, superposiciones 3D de Blender y ediciones de vídeo asistidas por agentes.

### Correcciones
- **Integraciones de agentes de programación y CLI**: Se mejoró la compatibilidad con Pi, Codex, Hermes, OpenCode, Cline, Antigravity y Warp para que las sesiones se inicien sin indicadores rotos ni rutas ausentes.
- **Modelos, visión, voz y seguimiento de costes actualizados**: Se actualizaron los valores predeterminados retirados en OpenAI, Anthropic, Gemini, Groq y OpenRouter. Se corrigieron casos límite de visión y transmisión de voz (AssemblyAI, Fish Audio, KiloCode) y se actualizaron las tarifas de coste de los proveedores.

## [2.9.8] - 2026-12-05

### Añadido
- **Tarjeta de resumen fija, lista de pasos en vivo y división de tareas**: Se reemplazó el banner superior de píldoras del hilo por una tarjeta flotante de resumen a la derecha (`Review +N -N`, Archivos, Terminal, Plugins, Subagentes, Tareas, Artefactos). Se añadió una lista de pasos en vivo integrada, conectada a `update_steps` y a la sincronización del plan de la CLI.
- **Panel lateral del visor de diferencias del hilo**: Haz clic en cualquier archivo modificado en la tabla de trabajo del hilo o en la tarjeta de resumen para abrir un visor de diferencias deslizable con vistas Unificada y Dividida, navegación entre archivos y función de copiar.
- **Editor de plan visual al estilo Photoshop**: El modal de Plan visual pasó a ser un editor por capas con herramientas flotantes, cambio de tamaño del lienzo, colores, deshacer/rehacer, panel de capas y exportación a PNG/PSD.
- **Controles nativos de música y del equipo en macOS**: Se añadió la reproducción de Spotify y Apple Music mediante AppleScript, control exacto del volumen por porcentaje y `machine_control` (brillo, modo oscuro, batería, Wi-Fi, Bluetooth, control de aplicaciones, bloqueo/suspensión y análisis de disco de solo lectura).
- **Monitor proactivo de valor e higiene**: Se añadieron comprobaciones de solo lectura en segundo plano para caídas de sitios, limpieza de Descargas antiguas (siempre con confirmación) y automatizaciones con fallos, con horas de silencio y una pestaña interactiva **Development -> Incoming -> Proactive**.
- **Marco de evaluación Battlefield y puerta de confianza previa al lanzamiento**: Se añadieron suites de evaluación en sandbox, deterministas y con LLM real (`scripts/battlefield_eval.py`), que cubren 134 herramientas activas sin esquemas retirados ni vacíos, además de un recolector de fallos del historial reciente.
- **Nombre de propietario personalizable y temas estacionales**: Se añadió en Ajustes un nombre de propietario personalizable y se mejoraron los temas estacionales del compositor.
- **Planificación respaldada por archivos (`<project>/planning/`)**: Se añadió almacenamiento en disco para `sitemap.json`, `pages/*.wire` y `tickets/*.md`, con botones para obtener el mapa del sitio, borrar e importar tickets en Markdown sin duplicados.
- **Diferencias del mapa del sitio, puerta de diseño y vigilante del proyecto**: Se añadieron bordes amarillo/verde para las diferencias del mapa del sitio, reglas deterministas de conformidad de diseño, construcción de tickets acotada y un vigilante de Kanban de 3 en 3 (`Backlog -> In Progress -> QA`).
- **"Archivar todo" en Kanban y mejoras en Informes**: Se añadió un botón Archivar todo en las columnas Completado. Los Informes ahora usan caché SWR, recolectores de sesiones de Claude Code y Antigravity, bloques de calendario que se arrastran para mover o cambiar de tamaño, controles de zoom y conciliación de entradas de tiempo de Tensology.
- **WebRTC remoto y enrutamiento de micrófono virtual**: Se ajustó la resolución predeterminada de WebRTC (1920x1200 a 15 FPS) para reducir el uso de CPU y de subida, se añadió el interruptor **Enable sound streaming** y se configuró el cambio automático de micrófono virtual en macOS para el pulsar para hablar remoto.

### Corregido
- **Filtro de silencio de Whisper y normalización de guiones**: Se filtraron las alucinaciones de Whisper en silencio (`"Thanks for watching."`, `"Subtitles by..."`) sin descartar comandos cortos reales. Se normalizaron los guiones largos y medios Unicode en transmisiones en vivo, chat guardado, TTS y mensajes salientes de Telegram.
- **Fiabilidad de ejecuciones, recuperación ante bloqueos y límites numéricos**: Las interrupciones por voz ahora se clasifican como `turn_cancelled` en lugar de ejecuciones fallidas. Se renovaron los temporizadores de progreso tras herramientas largas, se ajustaron los argumentos numéricos de Pydantic fuera de rango y caducaron los permisos de escritura obsoletos de 30 minutos.
- **Eliminados 12 falsos positivos de bloqueo de herramientas y añadidas aprobaciones en línea**: Se corrigieron falsos bloqueos por restricciones acotadas, solicitudes de varios elementos, expresiones casuales con `"no"` y redacciones de correo nuevas. Se añadieron botones Aprobar/Denegar de 90 s en Telegram y cobertura completa de pruebas aisladas de las 134 herramientas.
- **Se detuvo el secuestro por habla reflexiva y se corrigió el hilado de Gmail**: Las reflexiones personales, las hipótesis y las negaciones ya no activan herramientas automáticamente. Se corrigió el hilado de respuestas de `draft_email` en el primer intento y se eliminó un bloqueo tras reinicio en las búsquedas de correo.
- **Eliminados los turnos vacíos silenciosos y las alucinaciones de acciones**: Se añadieron reintentos acotados con respuesta alternativa honesta ante respuestas vacías del LLM, una protección contra afirmar acciones sin herramientas en todos los proveedores y se eliminaron los banners internos de error antes de enviar a Telegram.
- **Herramientas heredadas retiradas y esquemas reparados**: Se eliminaron 13 herramientas heredadas de flujos de trabajo, se repararon las 23 herramientas con parámetros que emitían esquemas vacíos y se limpiaron los endpoints de `/docs/` a `/api/agents` y `/api/development`.
- **Mejoras de voz, remoto e informes**: Se reforzó el calentamiento del pulsar para hablar, se amplió la tolerancia de pausa del modo continuo a 1,5 s, se filtró el grupo Automatizaciones de la barra lateral y se pulieron los modales de entradas de tiempo de Informes (con un mínimo de 18 minutos por bloque).

## [2.9.7] - 2026-12-03

### Añadido

- **Visualizaciones en vivo en el Reproductor.** El visualizador reacciona al audio mientras DecisionsAI habla. Haz clic para recorrer los estilos. Para activarlo o desactivarlo en un skin, abre ese skin en **Preferences → Skins** y usa el interruptor **Voice player**.
- Se añadió un interruptor de **Echo Cancellation (AEC)** debajo de **Hands-Free Mode** en los menús del Oracle y de la bandeja. El interruptor anula el modo de escucha actual.
- **[MailShot](https://github.com/tensology/mailshot)** es una aplicación de correo web al estilo Gmail que puedes ejecutar en tu propio servidor. Sincroniza el correo entrante desde un buzón IMAP, envía mediante SMTP y ofrece una interfaz en el navegador para leer, redactar, buscar y organizar el correo. Con el conector de DecisionsAI puedes buscar correos, leer mensajes o hilos completos, descargar adjuntos, crear y listar borradores, enviar con tu aprobación y eliminar mensajes.
- Development puede preparar una validación nueva para un ticket heredado cuando falta su evidencia original y enlazar a los revisores con el hilo de ejecución.

### Cambiado

- Las instalaciones nuevas inician con el Oracle a 100 px y el ancho del reproductor de voz en 2,4 veces el tamaño del Oracle. La proporción empieza bloqueada para que el reproductor escale con el Oracle.
- En macOS, cambiar a pulsar para hablar selecciona audio estándar. Cambiar al modo continuo selecciona el procesamiento de voz de Apple. Tanto la captura del micrófono como la reproducción por altavoces cambian en vivo, incluso durante una respuesta hablada.
- El despacho de tickets comprueba el backend y el modelo seleccionados contra la calificación de ejecución guardada antes de iniciar el trabajo. La validación y el cierre de los flujos de trabajo conservan la evidencia del ticket en revisión.

### Corregido

- Al iniciar la síntesis de voz se mantiene seleccionada la ruta de audio actual. El escritorio también transmite las respuestas de Fish Audio con un mejor manejo de las oraciones.
- Las solicitudes de eliminación de correo ahora usan el conector de correo y los errores de MailShot se muestran al usuario.
- Los seguimientos entrantes permanecen unidos al hilo del ticket al que pertenecen, y los flujos de trabajo terminados actualizan el historial de su automatización vinculada.
- Los horarios de las automatizaciones son más fáciles de editar en pantallas estrechas.

## [2.9.6] - 2026-11-24

### Nuevas funciones

- **Escritorio remoto por WebRTC.** La vista Computer transmite por WebRTC de forma predeterminada. El nuevo diseño da más espacio a la transmisión del escritorio, con los controles de teclado ocultos hasta que se necesitan. Los botones de monitor cambian entre pantallas y **All screens** las combina en un solo escritorio.
- **Respuestas de voz en streaming en Remote.** Fish Audio, OpenAI y ElevenLabs transmiten audio durante la síntesis. Kokoro transmite una oración a la vez. Remote reproduce el PCM a medida que llega y conserva una alternativa en Ogg. ([Cambio de streaming de audio](https://github.com/tensology/decisionsai/commit/b5493b4c166c84221865b49887da13fda554437e))
- **Diseñador visual de páginas.** Planning puede escanear un proyecto existente y convertirlo en un mapa de páginas, generar plantillas editables a partir de páginas renderizadas y previsualizar los cambios en tamaños de escritorio y móvil. El diseñador incluye deshacer, rehacer y eliminación de páginas.
- **Development guiado por tickets.** El trabajo de código aprobado se ejecuta en el hilo vinculado del ticket. Mover un ticket a **In Progress** inicia su temporizador y moverlo a **QA** lo pausa. Los revisores pueden devolver el trabajo a **In Progress** o marcarlo como **Complete**.

### Añadido

- Se añadieron skills compartidos para renovar interfaces genéricas, extraer tokens de diseño de sitios de referencia y probar flujos renderizados con Playwright CLI. El skill de UI/UX dirige a los agentes al especialista adecuado para cada solicitud.
- Se añadió entrada táctil estilo trackpad a la vista Computer de Remote. Doble toque hace doble clic, un toque con dos dedos hace clic derecho, deslizar con dos dedos desplaza y pellizcar hace zoom. Mantén presionado para arrastrar.
- Se añadió una biblioteca de Planning para widgets, diseños y plantillas reutilizables. Los planes se guardan en la carpeta de planificación del proyecto.
- Se añadieron renderizados de prueba que escriben fuera del proyecto y vistas previas de construcción de tickets para los agentes. Las plantillas conservan columnas, espaciado, componentes heredados y los vínculos entre controles y lógica de la aplicación.
- Se añadió la creación de varios tickets desde una sola conversación, conservando sus vínculos con el tablero y con el hilo de Development.
- Se añadió la reanudación de flujos de trabajo en la revisión de Development. La actividad de herramientas, los archivos modificados y los avisos permanecen en el hilo original.
- Se añadieron aprobaciones específicas por ticket para los cambios de código solicitados en el chat. Las tarjetas de aprobación están disponibles en el escritorio, en Telegram y en Remote. Las investigaciones distinguen entre ediciones locales y acceso a producción de solo lectura.
- Se añadió una clasificación de la bandeja de entrada que conserva los mensajes de origen y los adjuntos, y redacta un plan de corrección y una respuesta para revisión. Las correcciones compatibles pueden probarse en una copia y verificarse tras la aprobación. Los borradores de respuesta aceptan comentarios escritos o hablados.
- Se añadieron ajustes por chat de agente, modelo, voz y skin del Oracle, con selección de agente para los grupos de chat.
- Se añadieron cancelación de eco y soporte para interrumpir las respuestas habladas durante conversaciones de voz continuas en configuraciones compatibles.
- Se añadieron animaciones de Hayley y un skin de Llama con auriculares.
- Centro de memoria local compartida: MemPalace fijado en 3.11.0, con un único LaunchAgent `mempalace serve` solo en loopback (puerto 8766, token 0600). El adaptador de memoria de Decisions ahora pasa por el centro mediante MCP/HTTP, con un diario local como alternativa, y nunca abre Chroma mientras el centro está activo.
- `distr.core.mempalace.installer` (install/uninstall/status) y el arranque de primer uso (`firstrun.maybe_bootstrap`). `installer/install.sh` lo ejecuta de forma predeterminada.
- Conexión con los arneses de Claude Code, Codex, Cursor, Kilo (reenviador stdio) y Pi (skill). Se aplica solo a los arneses instalados, respalda las configuraciones, es idempotente y se puede quitar.
- Captura de frustración (Laya con respaldo de regex, con redacción activada de forma predeterminada) y una revisión nocturna cada dos noches que pone en cola propuestas para su aprobación y nunca las aplica automáticamente. Orden de revisores: codex, luego claude, luego el LLM de Decisions (OpenRouter `minimax/minimax-m3.1-flash`, luego el gratuito `thinkingmachines/inkling-small:free`).
- Interruptores de desactivación: el ajuste `frustration_capture`, `DECISIONS_FRUSTRATION_CAPTURE`, `DECISIONS_MEMPALACE_HUB` y `DECISIONS_MEMPALACE_HARNESS_WIRING`.
- En el modo de depuración para desarrolladores, una autorrevisión diaria puede señalar problemas recurrentes a partir de la actividad reciente y sugerir mejoras para su revisión. No edita archivos del proyecto.
- El orquestador puede vigilar Mailshot en busca de problemas de clientes (por ejemplo, una tarifa incorrecta en una factura), generar una propuesta en Telegram e Incoming con un plan de corrección y una respuesta redactada, y esperar la aprobación antes de cualquier escritura. No envía correo al cliente y no aplicará la tarifa propia de Tensology cuando no sea la tarifa acordada con el cliente.
- Planning puede convertir el plano de un proyecto y las plantillas de sus páginas en tickets de Backlog en un orden fijo: primero la plantilla base, luego las páginas en orden de dependencia, cada una con su plantilla de página, criterios de aceptación y notas de planificación.

### Cambiado

- Se elevó el límite de captura de WebRTC a 2560 × 1600 y se amplió el rango de bitrate para conservar el detalle en pantallas de alta resolución. ([Cambios de WebRTC](https://github.com/tensology/decisionsai/commit/a97503d439ff531c91dfff47a74ef545d2adc90c))
- Los escaneos de Planning ahora reconocen páginas renderizadas en el servidor y rutas de React declaradas en el código de la aplicación. Los escaneos omiten los bundles generados y reutilizan el último resultado cuando los archivos del proyecto no han cambiado.
- Se añadieron miniaturas de páginas y posiciones de nodos guardadas al mapa de Planning. La pestaña Data ahora combina los archivos del proyecto y el diagrama de la base de datos.
- La barra lateral de Development ahora muestra proyectos, tableros, flujos de trabajo y trabajo activo con controles de lectura. Planning enlaza al ticket correspondiente y Development marca los tickets vencidos.
- Las ejecuciones de flujos de trabajo bloqueadas ahora buscan el contexto faltante, como la ruta de un repositorio, y reintentan una vez antes de pedir información.
- El progreso de los trabajos pasó a un único mensaje de Telegram que se actualiza, y se añadió una línea de estado en Remote.
- Se alineó la franja de deslizar para cancelar de Remote con el botón de voz mantenido, se añadieron contadores para Boards e Incoming y se vinculó el botón de voz con el agente del hilo activo.
- El reproductor de lectura en voz alta ahora permanece abierto entre respuestas, maneja oraciones más largas y lee el contenido del portapapeles o el texto seleccionado cuando se le pide.
- Las solicitudes de visión ahora usan el modelo seleccionado e informan cuando no se admite la entrada de imágenes. Los resultados de búsqueda web incluyen títulos y enlaces a las fuentes.
- El arranque de MemPalace prefiere el paquete instalado sobre el clon de referencia. La minería de semillas se omite mientras el centro es dueño del palacio.
- Planning puede reutilizar una sesión de prueba local guardada para capturar páginas protegidas por inicio de sesión y adjuntar una página capturada a una ruta con ruta variable.
- El trabajo iniciado desde Gmail o desde la ejecución de un ticket informa de sus pasos sobre la marcha: un único mensaje de Telegram que se actualiza, o una línea de estado en la aplicación Remote cuando hay una sesión remota en vivo abierta. Los temporizadores de los hilos de Development siguen iniciándose con la ejecución y se pausan al terminar.
- La verificación de PMC también rechaza las herramientas de volcado de bases de datos (`pg_dump`, `pg_dumpall`, `mysqldump` y `sqlite3`), no solo los comandos anteriores de commit, push, deploy y migrate.

### Corregido

- Se corrigieron los enlaces de Jira que mostraban el proyecto o tablero equivocado y las actualizaciones de tablero que no reflejaban ediciones dentro de la misma columna.
- Se corrigieron las condiciones de carrera de aprobación entre Telegram e Incoming. Ambos canales actualizan la misma decisión y una clave de despacho compartida evita que el ticket se inicie dos veces. Las sugerencias de Initiative rechazadas y resueltas permanecen descartadas.
- Se corrigió la comprobación de caducidad del escritorio que impedía iniciar o combinar propuestas normales de Incoming. Las acciones caducadas de Initiative requieren una nueva aprobación.
- Se corrigió la pérdida de mensajes y pulsaciones de botones de Telegram durante breves desconexiones del escritorio. El relé los pone en cola hasta 15 minutos y los reproduce al reconectar. Los ID de callback se conservan entre reinicios para evitar ejecuciones repetidas.
- Se corrigió la desaparición de los controles de teclado y pantalla de Remote cuando se reconecta la transmisión WebRTC.
- Se corrigió la pérdida de respuestas de Remote durante las reconexiones del relé. Los reintentos de entrega conservan la solicitud original para que un seguimiento hablado reanude la misma ejecución.
- Se corrigió el audio duplicado cuando había varias páginas de Remote abiertas. Solo la página que hizo la solicitud reproduce la respuesta.
- Se corrigió que el chat pareciera detenido mientras `message_agent` esperaba la respuesta de otro agente. El chat muestra qué agente está respondiendo y borra el estado cuando termina la llamada. ([Corrección del progreso del agente](https://github.com/tensology/decisionsai/commit/7ec850a849c19b4a8feaf6dbd6fe60a0845cb59b))
- Se corrigió que las ejecuciones de flujos de trabajo se marcaran como fallidas mientras el modelo alternativo configurado aún estaba trabajando.
- Se corrigió que las respuestas reemplazadas se repitieran en el reproductor de lectura en voz alta.
- Se corrigió que las animaciones de Hayley no se reprodujeran en Safari, codificándolas como VP9 perfil 0. ([Corrección de animación en Safari](https://github.com/tensology/decisionsai/commit/8867ffcdb946066a18c4c46b80cee0196bb783d1))
- Se corrigió que las llamadas de LiteLLM en segundo plano ignoraran la clave de proveedor guardada en Ajustes. La comprobación de inicio solicita la configuración cuando no hay ningún proveedor utilizable.

### Seguridad

- Se bloqueó que las herramientas del proyecto lean archivos de credenciales y se redactaron los valores de credenciales reconocidos en la salida de herramientas y del chat.
- Se reemplazó el token de la URL de actualizaciones en vivo por un ticket de transmisión de un solo uso.
- Las capturas de vista previa de Planning se restringieron a solicitudes `GET`, de modo que renderizar una página no pueda enviar un formulario.

## [2.9.5] - 2026-11-07

### Añadido

- Se empaquetó la aplicación portátil para Apple Silicon como DMG.
- Se añadió la selección de motor de voz local y de voz durante la configuración, junto con la configuración de proveedores en la nube.
- Se añadió la búsqueda e instalación de actualizaciones desde Ajustes para las instalaciones con Git.
- Se añadió acceso independiente a Pi CLI en Development y se facilitó el colapso de la barra lateral.
- El DMG para Apple Silicon incluye Python y las dependencias nativas, por lo que la aplicación puede ejecutarse sin una instalación de Python aparte. Los ajustes y las descargas se guardan en macOS Application Support.
- Se añadieron descargas opcionales de voz con Vosk y Whisper y un paquete de medios de avatar aparte. Las descargas de modelos informan el progreso y se verifican antes de activarse.
- Se añadió una comprobación de actualizaciones en segundo plano a la aplicación de macOS incluida. Cuando hay una versión estable más reciente, la aplicación ofrece un enlace a la página de descarga para la instalación manual.
- Se añadieron un selector de sonido de notificación e hilos de flujo de trabajo compartidos.
- Se añadió una vista de propuestas de Incoming con pestañas separadas de Details, Tasks, Files y Source.
- Se añadió arrastrar para combinar las propuestas de Incoming que pertenecen al mismo proyecto.
- Se añadieron ventanas horarias cron, reglas de notificación y ejecución de solo lectura para las Automatizaciones programadas.
- Se añadieron la Respuesta rápida por correo en Incoming y la búsqueda de solo lectura en Gmail para los flujos de trabajo programados.
- Se añadió la publicación programada de un solo elemento multimedia en WhatsApp Status y un informe diferenciado para las pruebas sin efecto.
- Se añadieron clases de flujos de trabajo administrados y un enrutador de tickets que registra por qué eligió un flujo de trabajo.

### Cambiado

- Se hicieron más fiables las interrupciones del pulsar para hablar y se evitó que la voz en cola se acumule detrás de trabajo más reciente.
- Los informes de flujos de trabajo ahora distinguen las ejecuciones completadas de las detenidas y muestran el número de tokens informado por la herramienta de código.
- Las fotos de perfil de las conversaciones de WhatsApp vinculadas se guardan en caché local durante 24 horas.
- La lista de propuestas de Incoming se guarda en caché para que las actualizaciones puedan refrescarla sin vaciar la vista visible.
- Se ajustaron los diseños de Actions, Snippets y Settings para pantallas más pequeñas.
- Los contratos de flujos de trabajo administrados se actualizan en el lugar al iniciar, de modo que los flujos existentes reciban los cambios de fase.

### Corregido

- Se corrigió la búsqueda de personalidades de voz personalizadas y se mantuvo la voz configurada al abrir los ajustes del chat.
- Se corrigió que las nuevas ejecuciones de flujos de trabajo usaran enlaces retirados y marcaran pasos como completados cuando el resultado no era concluyente.
- Se corrigieron los cierres inesperados de la bandeja de macOS al iniciar o detener el pulsar para hablar y el dictado. Las actualizaciones de la bandeja ahora se ejecutan en el siguiente ciclo del bucle de eventos.
- Se corrigió el bucle de fallos al iniciar Whisper causado por una ruta incorrecta de la biblioteca nativa en `pywhispercpp`.
- Se corrigió que el chat en vivo perdiera los primeros tokens, incluidas las respuestas dictadas. El primer token puede crear la burbuja de respuesta y los eventos usan el ID de conversación al que se suscribe el navegador.
- Se corrigió que las actualizaciones del chat en vivo se detuvieran tras una reconexión de WebSocket. El navegador se vuelve a suscribir sin necesidad de recargar la página.
- Se corrigió que los tokens del chat aparecieran solo cuando la pestaña del navegador se activaba. Los tokens entrantes ya no dependen de un cuadro de animación para renderizarse.
- Se corrigió que las respuestas de Fish Audio se reprodujeran demasiado rápido cuando la síntesis y la reproducción aplicaban ambas la velocidad seleccionada.
- Se corrigió que la lectura en voz alta perdiera oraciones o pusiera en cola varias lecturas de la página About. Detener también funciona sin un chat activo.
- Se corrigieron las conversaciones de WhatsApp obsoletas tras un reinicio. Al reconectar se obtienen los mensajes perdidos e Incoming relaciona con más fiabilidad los ID de las conversaciones de WhatsApp vinculadas.
- Se corrigió que la detección lenta de dispositivos bloqueara al agente de voz. Las sondas ahora guardan los resultados en caché, esperan más tras los fallos y actualizan el dispositivo predeterminado cuando cambia.
- Se corrigió que las respuestas de correo usaran el ID de un hilo como dirección del destinatario.
- Se corrigieron los esquemas de herramientas anidados que rechazaban los proveedores estrictos como Gemini.
- Se limitó el tiempo de espera de la consulta de memoria para que un servicio de memoria local lento no pueda detener cada turno del chat.
- Se corrigió que Initiative propusiera repetidamente trabajo que no podía avanzar.
- Se conservó el flujo de trabajo enrutado cuando falló la actualización de su hilo de Development.
