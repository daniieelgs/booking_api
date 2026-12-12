---
name: booking-ux-legal-integrator
description: |
  Integra las páginas legales en el enrutado y footer de la web, implementa el banner y panel
  de configuración de cookies conforme a la AEPD (sin dark patterns y bloqueando scripts hasta
  el consentimiento) e incorpora los checkboxes y textos de primera capa en el flujo de reservas.
allowed-tools: Read, Write, Edit, Glob, Grep
---

# Booking UX & Legal Integrator

Implementa los requisitos técnicos y de interfaz de usuario necesarios para que los textos legales tengan validez jurídica en España y la UE.

## Reglas de Implementación UI/UX

1. **Accesibilidad Permanente en el Footer:**
   - Añade enlaces visibles en el pie de página de todas las vistas hacia:
     - *Aviso Legal*
     - *Política de Privacidad*
     - *Política de Cookies*
     - *Términos y Condiciones de Reserva*
     - Un botón/enlace interactivo **"Configurar cookies"** que permita reabrir el modal de preferencias en cualquier momento.

2. **Banner y Panel de Cookies (Criterios Guía AEPD):**
   - **Prohibición de Dark Patterns:** Los botones **"Aceptar todas"** y **"Rechazar todas"** deben estar en la primera capa del banner, al mismo nivel visual, con idéntico tamaño, prominencia y contraste. Está prohibido ocultar el rechazo bajo un enlace pequeño o exigir más clics para rechazar que para aceptar.
   - **Tercer botón:** Incluir botón **"Configurar"** que abra un panel granular con interruptores (*toggles*) desactivados por defecto para *Analíticas* y *Marketing*, y un indicador fijo (no desactivable) para *Técnicas/Necesarias*.
   - **Bloqueo Técnico Real (Cookie Gate):** Garantiza en el código que ningún script de terceros no esencial (Analytics, Pixel, mapas con cookies) se cargue ni ejecute antes de que el usuario guarde un consentimiento positivo para esa categoría.

3. **Formularios de Reserva y Contacto (Consentimiento Válido):**
   - Inserta el resumen informativo de **Primera Capa RGPD** (Responsable, Finalidad, Legitimación, Derechos + enlace a Política de Privacidad).
   - **Checkboxes desmarcados por defecto:**
     - `[ ] He leído y acepto la Política de Privacidad y los Términos y Condiciones de Reserva.` (Obligatorio para habilitar el envío).
     - `[ ] Acepto recibir comunicaciones comerciales y promociones del salón.` (Opcional, separado del anterior; nunca condicionar la reserva a marcar esta casilla).
     - Si el formulario recoge alergias/datos de salud: `[ ] Consiento expresamente el tratamiento de los datos sobre alergias o sensibilidad capilar facilitados para prestar el servicio de forma segura.` (Obligatorio solo si se rellena ese campo).

4. **Trazabilidad del Consentimiento (Backend/BD):**
   - Si el proyecto tiene backend/base de datos de reservas, asegúrate de guardar junto con cada reserva:
     - `privacy_policy_accepted_at` (timestamp ISO 8601)
     - `legal_version` (ej. `"1.0.0"`)
     - `marketing_consent` (booleano)