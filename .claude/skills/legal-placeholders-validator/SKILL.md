---
name: legal-placeholders-validator
description: |
  Valida la calidad, coherencia técnica y cumplimiento normativo de las páginas legales generadas
  y su integración en el código antes de dar la tarea por finalizada. Detecta placeholders sin
  rellenar, referencias a leyes extranjeras o discrepancias entre el código y las tablas de cookies.
allowed-tools: Read, Glob, Grep
---

# Legal Placeholders & Compliance Validator

Ejecuta esta auditoría de control de calidad (QA) sobre todos los archivos legales y componentes UI modificados antes de entregar el resultado final al usuario.

## Checklist de Verificación Obligatoria

1. **Detección de Placeholders y Datos Inventados:**
   - Busca en todo el proyecto cadenas como `«TODO:`, `[NOMBRE`, `[NIF`, `[DIRECCION`, `example.com`, `12345678A` o `Lorem ipsum`.
   - Lista exactamente en qué archivo y línea quedan campos pendientes de rellenar por el propietario de la peluquería.

2. **Prohibición de Normativa Extranjera o Genérica:**
   - Verifica mediante búsqueda (`Grep`) que no aparezcan términos como `CCPA`, `CalOPPA`, `DMCA`, `Delaware`, `California` ni referencias a legislación de otros países.
   - Comprueba que se citan correctamente **LSSI-CE**, **RGPD**, **LOPDGDD** y **AEPD**.

3. **Coherencia Cruzada (Código vs. Textos):**
   - Compara `legal-audit-report.json` con la **Política de Cookies**: toda cookie o entrada en `localStorage` no estrictamente técnica que exista en el código debe figurar en la tabla de la Política de Cookies.
   - Compara los proveedores externos detectados en el código con el apartado de **Destinatarios** de la Política de Privacidad.

4. **Auditoría UI de Dark Patterns:**
   - Revisa el componente del banner de cookies para confirmar que los botones de Aceptar y Rechazar tienen estilos equivalentes y que los checkboxes de los formularios tienen `checked={false}` (o sin atributo `checked`) por defecto.

5. **Aviso Legal Profesional (Disclaimer):**
   - Incluye siempre en tu informe final la advertencia de que estos textos son borradores técnicos generados conforme a la normativa vigente y deben ser revisados por un abogado o asesor legal antes de la puesta en producción definitiva.