import * as z from 'zod'

/**
 * The API contract: SPEC-BACKEND.md sections 6.3 and 6.4, snake_case.
 * Identity fields are strict, so a changed contract fails here and nowhere else.
 * Extra facts may be missing; then they become null and the UI leaves them out.
 */
const text = z.string().nullish().transform((v) => v || null)
const num = z.number().nullish().transform((v) => v ?? null)
const flag = z.boolean().nullish().transform((v) => v ?? false)
const list = <T extends z.ZodType>(item: T) => z.array(item).nullish().transform((v) => v ?? [])
const idOrNull = z.union([z.string(), z.number()]).nullish().transform((v) => (v === null || v === undefined ? null : String(v)))
/** Positions are strings such as "1.5". Accept a number too. */
const position = z.union([z.string(), z.number()]).nullish().transform((v) => (v === null || v === undefined || v === '' ? null : String(v)))

export const refSchema = z.object({ id: z.union([z.string(), z.number()]).transform(String), name: z.string() })
export const seriesRefSchema = z.object({ id: idOrNull, name: z.string(), position, total: num })

export const libraryItemSchema = z.object({
  id: z.number(),
  work_id: text,
  title: z.string(),
  author: z.string().nullish().transform((v) => v ?? ''),
  cover_url: text,
  series_name: text,
  series_position: position,
  format: text,
  size_bytes: num,
  on_kobo: z.boolean(),
  kobo_status: z.string(),
  warning: text,
  ready_at: text,
  downloaded_by_kobo_at: text,
  confirmed_at: text,
  reading: z
    .object({ status: z.string(), progress: num, minutes_left: num, updated_at: text, restore_to: num })
    .nullish()
    .transform((v) => v ?? null),
  added_at: text,
})

/** A job as it sits inside a WorkCard: without its own work. */
export const jobCoreSchema = z.object({
  id: z.union([z.string(), z.number()]).transform(String),
  origin: z.string().nullish().transform((v) => v ?? 'request'),
  title: text,
  state: z.string(),
  progress: num,
  bytes_done: num,
  bytes_total: num,
  state_changed_at: text,
  progress_at: text,
  status_text: text,
  reason_code: text,
  reason: text,
  actions: list(z.string()),
  candidate_count: num,
  replaces_item_id: num,
  library_item_id: num,
  providers: list(z.object({ name: z.string(), result: z.string(), message: text })),
  created_at: text,
  updated_at: text,
})

export const workCardSchema = z.object({
  id: z.string(),
  title: z.string(),
  subtitle: text,
  authors: list(refSchema),
  cover_url: text,
  year: num,
  release_date: text,
  series: seriesRefSchema.nullish().transform((v) => v ?? null),
  genres: list(z.string()),
  kind: z.enum(['book', 'collection', 'graphic', 'companion']).nullish().catch('book').transform((v) => v ?? 'book'),
  rating: z.object({ value: z.number(), count: num, source: text }).nullish().transform((v) => v ?? null),
  instant: flag,
  library: libraryItemSchema.nullish().transform((v) => v ?? null),
  job: jobCoreSchema.nullish().transform((v) => v ?? null),
  reason: text,
})

export const jobSchema = jobCoreSchema.extend({ work: workCardSchema.nullish().transform((v) => v ?? null) })

export const workDetailSchema = workCardSchema.extend({
  description_html: text,
  series_books: list(workCardSchema),
  more_by_author: list(workCardSchema),
})

/** Items stay `unknown` here, because each rail must be able to fail alone. */
export const homeSchema = z.object({
  shelves: z.array(z.object({ key: z.string(), title: text, items: z.array(z.unknown()) })),
  chips: list(z.object({ key: z.string(), title: z.string(), kind: z.string().nullish() })),
  hero: z.unknown().optional(),
})

export const heroSchema = z.object({ kind: z.string(), title: text, work: workCardSchema, blurb: text })

const page = <T extends z.ZodType>(item: T) => z.object({ items: z.array(item), next_cursor: text })
export const worksPageSchema = page(workCardSchema).extend({ title: text })
export const libraryPageSchema = page(libraryItemSchema)

const topRef = refSchema.extend({ book_count: num })
export const searchSchema = page(workCardSchema).extend({
  authors: list(topRef),
  series: list(topRef),
  corrected_query: text,
  partial: flag,
})

export const authorSchema = z.object({
  id: z.string(),
  name: z.string(),
  bio: text,
  photo_url: text,
  series: list(z.object({ series: refSchema, items: z.array(workCardSchema) })),
  standalone: list(workCardSchema),
  collections: list(workCardSchema),
})

export const seriesSchema = z.object({
  id: z.string(),
  name: z.string(),
  description: text,
  items: z.array(workCardSchema),
})

export const candidatesSchema = z.object({
  items: z.array(
    z.object({
      id: z.number(),
      source_label: text,
      provider: text,
      title: z.string(),
      author: text,
      format: z.string(),
      size_bytes: num,
      language: text,
      recommended: flag,
      warnings: list(z.string()),
    }),
  ),
  hidden: list(z.object({ title: text, reason: text })),
})

export const activitySchema = z.object({
  now: z.string(),
  active: z.array(jobSchema),
  events: list(
    z.object({ at: z.string(), job_id: idOrNull, title: text, state: z.string(), message: text }),
  ),
})

export const koboSchema = z.object({
  now: text,
  api_endpoint: z.string(),
  conf_line: z.string(),
  waiting_count: num,
  devices: list(
    z.object({
      model: text,
      firmware: text,
      last_contact_at: text,
      last_sync_at: text,
      last_sync_ok: z.boolean().nullish().transform((v) => v ?? null),
    }),
  ),
})

export const sessionSchema = z.object({
  user: z.object({ id: z.number(), name: z.string(), is_admin: flag }).nullish().transform((v) => v ?? null),
  auth_mode: z.string().nullish().transform((v) => v ?? 'pin'),
  people: z.array(refSchema).nullish().transform((v) => v ?? null),
  needs_setup: z.boolean().nullish().transform((v) => v ?? null),
})

/** The spec names the content of this answer but not its fields, so read it with care. */
const providerSchema = z.looseObject({
  name: z.string(),
  label: text,
  enabled: z.boolean().nullish(),
  configured: z.boolean().nullish(),
  ok: z.boolean().nullish(),
  healthy: z.boolean().nullish(),
  status: text,
  message: text,
  checked_at: text,
  last_checked_at: text,
})
export const systemSchema = z.looseObject({
  now: text,
  providers: z
    .union([z.array(providerSchema), z.record(z.string(), z.looseObject({}))])
    .nullish()
    .transform((v) => {
      if (!v) return []
      return Array.isArray(v) ? v : Object.entries(v).map(([name, rest]) => providerSchema.parse({ ...rest, name }))
    }),
})

export type ApiWorkCard = z.output<typeof workCardSchema>
export type ApiWorkDetail = z.output<typeof workDetailSchema>
export type ApiJobCore = z.output<typeof jobCoreSchema>
export type ApiJob = z.output<typeof jobSchema>
export type ApiLibraryItem = z.output<typeof libraryItemSchema>
