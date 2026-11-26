# Dashboard de observabilidad (Etapa 3)

Es un dashboard Streamlit **local y de sólo lectura** sobre los resultados del motor de auditoría.
No agrega métricas ni reglas: todo valor numérico sale de `auditor.report.build_report`, el mismo
cálculo que usa `audit`.

## Arquitectura

```
JSONL versionado ──(ingest, paso explícito)──► audit.db (local, ignorada por git)
                                                   │  SQLite mode=ro
                                                   ▼
             storage.connect_readonly ─► report.build_report  (motor de la Etapa 2)
                                                   │
                    dashboard/data.py: selecciona, agrupa y formatea (sin Streamlit)
                                                   │
                    dashboard/app.py: UI de Streamlit (4 vistas, navegación)
```

- **`storage.connect_readonly`** abre la base con `mode=ro`:
  - no crea tablas ni vistas y cualquier escritura falla;
  - exige el `db_schema_version` esperado y las tres vistas;
  - si la base no existe, el dashboard muestra el comando de preparación y no crea nada.
- **`dashboard/data.py`** adapta la salida del motor:
  - no importa Streamlit, así que se testea sin él;
  - lo único que agrega es agrupar los mismos incidentes por herramienta o modelo de origen,
    sin recalcular nada.
- **`dashboard/app.py`** contiene la UI:
  - el resultado se cachea en memoria con `st.cache_data`, con clave en la ruta y la fecha de
    modificación de la base y de la tabla de precios;
  - la navegación se resuelve con `session_state`: el botón de un hallazgo cambia la sección al
    explorer y selecciona la ejecución.
- **`.streamlit/config.toml`** configura el servidor (respaldo de los flags del comando):
  - sólo `127.0.0.1`;
  - `gatherUsageStats = false`, para que Streamlit no envíe telemetría;
  - sin file watcher.

No hay backend, API ni base adicional, y el dashboard no escribe archivos.

## Ejecución

```bash
uv sync --extra dashboard
uv run python -m auditor ingest data/fixtures/executions.jsonl --db audit.db   # preparación
uv run --extra dashboard streamlit run --server.address 127.0.0.1 --browser.gatherUsageStats false src/auditor/dashboard/app.py -- --db audit.db
```

- Sintaxis: `streamlit run [OPCIONES DE STREAMLIT] SCRIPT -- [ARGUMENTOS DEL DASHBOARD]`. Los
  flags de Streamlit van antes del script; `--db` y `--prices`, después de `--`.
- `--server.address 127.0.0.1` y `--browser.gatherUsageStats false` van explícitos porque
  Streamlit sólo lee `.streamlit/config.toml` del directorio actual: lanzado desde otra carpeta,
  sin los flags, escucharía en todas las interfaces y enviaría estadísticas de uso. Los flags
  tienen prioridad sobre cualquier `config.toml`.
- Directorio de trabajo: la raíz del proyecto. Desde ahí se resuelven el script y `--db`
  (o `AUDIT_DB`); una ruta relativa se interpreta respecto del directorio actual. La tabla de
  precios por defecto se resuelve desde la raíz del proyecto, sin depender del directorio.
- Para usar otra tabla de precios: `-- --db audit.db --prices ruta.json`.
- Si el puerto 8501 está ocupado: `--server.port <puerto>` antes del script.

## Vistas

| Vista | Contenido | Qué no hace |
|---|---|---|
| Estado operativo | ejecuciones por status (todas las categorías, con tabla y barra), tasa de éxito con numerador y denominador, sin cierre separado de fallidas, retries recuperados y agotados, latencia con `n` por grupo, y un resumen compacto de calidad de datos (conteo por categoría) con las advertencias completas en un expander | no cuenta `sin_cierre` como fallo ni publica percentiles con muestra insuficiente |
| Incidentes y hallazgos | los 11 incidentes deduplicados (por tipo/código, por herramienta o modelo, y detalle), y los hallazgos ordenados alta → media → baja con filtro por severidad, cada uno en un expander (el primero abierto) con regla, métrica, denominador, severidad, recomendación y botones a cada ejecución de la evidencia | no presenta correlaciones como causas; las recomendaciones son textos fijos por regla |
| Tokens y costos | tokens conocidos (cota inferior), **costo SIMULADO** calculable (tarjeta redondeada `USD 0,3913`; valor exacto `0.3912614` en el detalle), cobertura 42/48, motivos (suman 9) y una fila por cada una de las 6 llamadas no calculables, desglose por proveedor/modelo y por resultado del attempt | no muestra un faltante como 0, no presenta el costo como factura ni como total completo |
| Execution Explorer | selector, accesos a `exe-0007` (429 y recuperación), `exe-0016` (retries agotados) y `exe-0031` (consumo elevado), cadena `retry_of`, attempts, steps con tokens y costo, eventos cronológicos con `+ms` desde el inicio, e incidentes y hallazgos asociados | no completa eventos, estados ni timestamps ausentes; sin inicio observado, el `+ms` queda `n/d` |

Convenciones de presentación:

- `n/d` significa que el sistema de origen no reportó el dato; nunca es 0.
- `(desconocido)` significa que no se informó proveedor o modelo.
- Una suma de tokens 0 en un grupo sin usage reportado significa *sin dato*, no consumo cero.
- Las columnas completamente enteras son numéricas (ordenan como números); las que tienen
  faltantes son texto para poder mostrar `n/d`.
- Tablas anchas: columnas de identificador fijadas al desplazarse y columnas de texto largo
  más anchas; ninguna columna se elimina. El modo pantalla completa de cada tabla muestra todo.
- Los mensajes de error que se muestran son los ya sanitizados en la ingesta. Nunca se muestran
  `metadata` ni payloads.

## Tests

`tests/test_dashboard.py` cubre:

- que el reporte del dashboard sea idéntico al del motor;
- los valores mostrados frente a los del motor (82,9 % con 34/41, 0.3912614 y 42/48), también
  en lo que renderiza cada una de las cuatro vistas (11 incidentes, 10 hallazgos, `exe-0016`);
- que los faltantes se muestren como `n/d`;
- la ejecución sin cierre (`exe-0040`) y la consistencia de los casos destacados;
- la navegación hallazgo → ejecución → hallazgo;
- la conexión de sólo lectura y que ningún archivo cambie al navegar las cuatro vistas;
- la base inexistente;
- la privacidad: con `sensitive.jsonl` ingerido, ningún literal sensible aparece en el texto
  renderizado.

Los tests de renderizado usan `streamlit.testing.v1.AppTest` y se omiten si el extra `dashboard`
no está instalado.

## Limitaciones y decisiones pendientes

- El motor recalcula el reporte al abrir el dashboard y cuando cambia la base. Es instantáneo con
  42 ejecuciones; con volúmenes grandes convendría leer un reporte JSON pregenerado.
- Las tablas muestran valores como texto, para poder mostrar `n/d` sin convertir faltantes en 0.
  Las columnas con algún faltante siguen ordenando lexicográficamente (Streamlit no permite
  mostrar un nulo numérico como `n/d`).
- Los títulos de hallazgo vienen del motor y conservan su redacción (p. ej. "1 ejecuciones
  sin cierre observado"); corregirlos cambiaría el reporte JSON/Markdown de la Etapa 2.
- La tarjeta de costo usa coma decimal (`USD 0,3913`); el resto de las cifras usa punto.
- Los casos destacados son una guía del dataset sintético (lista fija). Sólo aparecen si existen
  en la base, y un test verifica que su descripción coincide con el motor.
- Las advertencias `Pandas4Warning` de los tests vienen del propio Streamlit con pandas 3.1; no
  afectan el resultado.
- Sin autenticación: el servidor escucha sólo en `127.0.0.1`.
