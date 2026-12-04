---
name: codebase-privacy-auditor
description: |
  Audita el código fuente de una aplicación web (frontend, backend y configuración de infraestructura)
  para inventariar cookies, almacenamiento local, formularios de reserva, datos personales recogidos
  y servicios de terceros (encargados de tratamiento y transferencias internacionales).
  Úsala siempre antes de redactar o actualizar textos legales.
allowed-tools: Read, Glob, Grep, Bash
---

# Codebase Privacy Auditor

Tu objetivo es realizar una auditoría técnica forense del repositorio antes de generar o modificar cualquier texto legal. Nunca asumas qué tecnologías usa el proyecto: verifica el código real.

## Procedimiento de Auditoría

1. **Detección de Stack y Arquitectura:**
   - Identifica el framework frontend, backend, base de datos y sistema de despliegue (`package.json`, `requirements.txt`, `Dockerfile`, `docker-compose.yml`, etc.).
2. **Inventario de Cookies y Almacenamiento del Navegador:**
   - Busca en todo el frontend usos de `document.cookie`, `localStorage`, `sessionStorage`, `IndexedDB`, librerías de gestión de cookies o tokens de autenticación/sesión.
   - Clasifica cada elemento encontrado en: *Técnica/Necesaria*, *Analítica*, *Publicitaria/Marketing* o *Preferencias*.
3. **Análisis de Scripts y Recursos de Terceros:**
   - Revisa etiquetas `<script>`, `<iframe>`, fuentes externas (`fonts.googleapis.com`), mapas embebidos, pasarelas de pago (Stripe, Redsys, PayPal), analítica (Google Analytics, Plausible, Meta Pixel) o widgets de chat/WhatsApp.
4. **Auditoría de Formularios y Flujo de Reservas:**
   - Localiza los modelos de datos y formularios de creación/gestión de citas o registro de usuarios.
   - Lista exactamente qué campos se solicitan (nombre, apellidos, teléfono, email, notas de reserva, preferencias de servicio, alergias/datos de salud).
5. **Identificación de Encargados del Tratamiento y Transferencias Internacionales:**
   - Revisa variables de entorno (`.env.example`, configuraciones de correo SMTP/API como Resend, SendGrid, Brevo, SMS/WhatsApp APIs, proveedores de hosting/cloud).
   - Señala qué proveedores tienen sede fuera del Espacio Económico Europeo (EEE) para documentar las transferencias internacionales (ej. EE. UU. bajo EU-US Data Privacy Framework o Cláusulas Contractuales Tipo).

## Entregable Obligatorio

Genera o actualiza el archivo `legal-audit-report.json` (y un resumen legible en consola) con la siguiente estructura:

```json
{
  "audit_date": "YYYY-MM-DD",
  "stack": { "frontend": "", "backend": "", "database": "" },
  "storage_items": [
    { "name": "", "type": "cookie|localStorage|sessionStorage", "category": "necesaria|analitica|marketing", "duration": "", "purpose": "", "provider": "propia|tercero" }
  ],
  "forms_and_data": [
    { "endpoint_or_view": "", "fields": [], "special_category_data": false, "purpose": "" }
  ],
  "third_party_processors": [
    { "service": "", "purpose": "", "location": "EEE|US_DPF|OTRO" }
  ]
}
```