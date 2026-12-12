---
name: es-eu-web-compliance
description: |
  Redacta y actualiza páginas legales (Aviso Legal, Política de Privacidad, Política de Cookies
  y Términos de Uso / Condiciones de Reserva) adaptadas estrictamente a la legislación española
  y europea (LSSI-CE, RGPD, LOPDGDD, Guía de Cookies AEPD y TRLGDCU) para una web de peluquería
  con sistema de reservas online.
allowed-tools: Read, Write, Edit, AskUserQuestion
---

# Spanish & EU Web Compliance (Peluquería & Reservas)

Redacta los documentos legales basándote exclusivamente en los hallazgos de `legal-audit-report.json` y en los datos reales del titular almacenados en `legal-config.json`. Nunca inventes datos mercantiles ni uses legislación extranjera (prohibido citar CCPA, leyes de EE. UU. o tribunales fuera de España).

## Marco Normativo Obligatorio

1. **LSSI-CE (Ley 34/2002, de Servicios de la Sociedad de la Información y de Comercio Electrónico)**
2. **RGPD (Reglamento UE 2016/679) y LOPDGDD (Ley Orgánica 3/2018)**
3. **Guía sobre el uso de las cookies de la AEPD (Agencia Española de Protección de Datos)**
4. **TRLGDCU (Real Decreto Legislativo 1/2007, Ley General para la Defensa de los Consumidores y Usuarios)**

## Paso 1: Captura y Persistencia de Datos del Titular (`legal-config.json`)

Lee `legal-config.json` si existe. Si faltan datos obligatorios, pídelos al usuario agrupados de forma clara y guárdalos en `legal-config.json` para que futuras ejecuciones sean idempotentes. Si el usuario pide aplazar algún dato, inserta literalmente `«TODO: NOMBRE_CAMPO»`.

**Datos requeridos:**
- **Titular:** Nombre completo (si es autónomo) o Razón Social (si es SL/SA), NIF/CIF, domicilio físico del salón en España, correo electrónico de contacto, teléfono y datos de inscripción en el Registro Mercantil (si es sociedad).
- **Negocio y Reservas:** Dominio web, política de cancelación/modificación de citas (antelación mínima en horas), política de retrasos y *no-shows* (inasistencias), y si se cobra señal/pago anticipado o el pago es presencial en el salón.
- **Tratamientos Especiales:** Confirmar si el formulario de reserva permite indicar alergias a tintes, productos químicos o patologías capilares (esto activa el Art. 9 RGPD sobre datos de salud).

## Paso 2: Estructura de los 4 Documentos Legales

Genera las páginas legales (en el formato que use el proyecto: Markdown, HTML, TSX/JSX, Vue, Astro, etc.) siguiendo estas reglas estrictas:

### A. Aviso Legal (Art. 10 LSSI-CE)
- Identificación completa del titular (nombre/razón social, NIF/CIF, domicilio, email, teléfono, datos registrales si aplica).
- Objeto del sitio web (información de servicios de peluquería y gestión de citas).
- Propiedad intelectual e industrial de textos, logotipos e imágenes.
- Responsabilidad de contenidos y enlaces externos.
- Legislación aplicable y jurisdicción: **Legislación española**. Si el usuario actúa como consumidor, serán competentes los juzgados y tribunales del domicilio del consumidor (Art. 90.2 TRLGDCU).

### B. Política de Privacidad (Arts. 13-14 RGPD y Art. 11 LOPDGDD)
- **Responsable del tratamiento:** Identidad y contacto del titular.
- **Finalidades y Base Jurídica (Art. 6 RGPD):**
  - *Gestión de reservas y prestación del servicio:* Ejecución de un contrato o medidas precontractuales (Art. 6.1.b RGPD).
  - *Recordatorios de cita (email/SMS/WhatsApp):* Ejecución del servicio / interés legítimo operativo.
  - *Atención de consultas:* Consentimiento del interesado (Art. 6.1.a RGPD) o medidas precontractuales.
  - *Envío de promociones/newsletter (si aplica):* Consentimiento expreso (Art. 6.1.a RGPD) o Art. 21.2 LSSI-CE si ya es cliente y sobre servicios similares, ofreciendo siempre baja gratuita.
  - *Datos de alergias o intolerancias (si el formulario los recoge):* Consentimiento explícito del interesado (Art. 9.2.a RGPD).
- **Plazos de conservación:** Durante la relación contractual y posteriormente bloqueados durante los plazos legales de prescripción (fiscales/mercantiles: 4 a 6 años).
- **Destinatarios y Transferencias Internacionales:** Listar exactamente los encargados detectados en `legal-audit-report.json` (hosting, envío de emails, etc.) y las garantías si están fuera del EEE.
- **Derechos de los usuarios:** Acceso, rectificación, supresión, oposición, limitación del tratamiento y portabilidad, indicando el email de ejercicio y el derecho a reclamar ante la **Agencia Española de Protección de Datos (www.aepd.es)**.

### C. Política de Cookies (Art. 22.2 LSSI-CE y Guía AEPD)
- Definición clara y tipos de cookies según entidad gestora, plazo y finalidad.
- **Tabla exacta de cookies:** Listar únicamente las cookies y almacenamientos detectados en `legal-audit-report.json` con columnas: `Nombre`, `Titular (Propia/Tercero)`, `Finalidad`, `Duración` y `Tipología`.
- **Gestión y revocación:** Instrucciones para abrir el panel de configuración de cookies de la web y enlaces a la configuración de los principales navegadores (Chrome, Firefox, Safari, Edge).

### D. Términos de Uso y Condiciones de Reserva (LSSI-CE y TRLGDCU)
- Proceso de reserva paso a paso, confirmación de cita y validez de los precios (indicando siempre si incluyen el **IVA aplicable** y si son precios cerrados o orientativos sujetos a diagnóstico capilar en salón).
- **Política de Cancelación, Modificación y No-Show:** Reglas claras sobre con cuántas horas de antelación se puede cancelar o reprogramar sin penalización.
- **Derecho de Desistimiento (Art. 103.l TRLGDCU):** Informar expresamente que, conforme al artículo 103.l) del TRLGDCU, no será aplicable el derecho de desistimiento a los servicios de esparcimiento o servicios con fecha o periodo de ejecución específicos (reservas de cita en peluquería para un día y hora concretos), sin perjuicio de la política de cancelación gratuita ofrecida por el salón.
- Normas de comportamiento en el establecimiento y admisión.

## Paso 3: Cláusula Informativa de Primera Capa (Para Formularios)
Genera también el bloque de texto resumido (Primera Capa RGPD) para colocar justo encima del botón de envío en el formulario de reserva y contacto, con enlace directo a la Política de Privacidad.