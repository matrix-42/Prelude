<!-- Prompt: ROUND2_DATA_MODEL_PROMPT -->
<!-- Variables (names only — braces here would be format-substituted): page_title, entity_content, enum_content, dto_content -->

You are analyzing the data model for the **{page_title}** module.

Below are the ENTITY classes, ENUMS, and DTOs for this module.

<entities>
{entity_content}
</entities>

<enums>
{enum_content}
</enums>

<dtos>
{dto_content}
</dtos>

## Tools available

You have access to **Read**, **Grep**, and **Glob** — that is the whole tool surface, with no shell and no tool that writes. The content below is only the files we already classified as belonging to this module. It is INCOMPLETE — for sections 5 (reverse references) and 6 (aggregation patterns) you MUST use the tools to search the full codebase. Do not guess; verify by reading files.

## Analysis

Produce a detailed analysis:

1. **Entities**: List every entity with its table name, all fields (name, type, constraints), and relationships (FK, OneToMany, ManyToOne).

2. **Enums**: List every enum with ALL its values and what each value means.

3. **DTOs**: Describe the DTO hierarchy — which are abstract, which are concrete subtypes, what fields each adds.

4. **Direct Relationships**: How do entities relate to each other within this module? What are the mapping / junction tables?

5. **External / Reverse References (IMPORTANT — USE TOOLS)**: For each entity, enum, or DTO in this module, find how it is referenced BY OTHER modules. **Use Grep to search the whole codebase.** Do not guess.

   For each entity / DTO you identified in sections 1-3:
   a) **Grep for the ID field name**: e.g., if entity is `Certificate`, grep for `certId`, `certificateId`, `cert_id`. Also try lowercase/plural variants.
   b) **Grep for the type name**: e.g., `CertificateVo`, `ServerCertificate`, `TrustedCertificate` — to find declarations of fields typed as this entity.
   c) **Grep for ORM annotations targeting this entity**:
       - Java/JPA: `@ManyToOne`, `@OneToMany`, `@OneToOne`, `@JoinColumn`, `@ManyToMany` where the target type is in this module
       - Django: `ForeignKey(ThisEntity)`, `OneToOneField(ThisEntity)`
       - SQLAlchemy: `relationship(ThisEntity)`, `Column(ForeignKey('this_entity.id'))`
       - TypeORM: `@ManyToOne(() => ThisEntity)`
       - Prisma: `@relation` targeting this entity
       - GORM: struct fields of type `*ThisEntity`
   d) For each hit, Read the surrounding code to confirm the reference is real (not just a coincidentally named variable).

   Produce a reverse-reference table:

   | Entity / DTO | Referenced by (external class) | Via field / annotation | In which module/package |
   |---|---|---|---|

   Cite each row with the actual file path. If tool searches return nothing for some entity, say "no external references found" for that row.

6. **Aggregation / Transitive Collection Patterns (IMPORTANT — USE TOOLS)**: Find any class that walks a graph of references and AGGREGATES related objects into a composite result. **Use Grep to search the whole codebase.**

   Search patterns:
   - Method names: `collectAll*`, `gatherAll*`, `mergeAll*`, `flatten*`, `resolveReferences*`, `getAll*Recursive*`, `walk*`, `traverse*`, `extractAll*`, `getRecursive*`
   - Services ending in `RevisionService`, `SnapshotService`, `ExportService`, `BackupService`, `BuilderService`
   - Provider/consumer patterns: `getProviderIDsOf`, `getProvidedIds`, `getDependencies`, `getReferenced*`
   - Assembly classes: `*Assembler`, `*Builder`, `*Composer`, `*Factory` that produce composite DTOs

   For each aggregation you find, follow it by Read'ing the actual method body to understand:
   - The container class (what is being built) — *include its full class path*
   - The walk direction (what references are followed, step by step)
   - The final result (what set ends up in the container)
   - **Whether any entity/DTO from THIS module ends up transitively in the container**, even indirectly through 2+ hops of references. If yes, document the full chain (e.g., `Certificate → TLSServiceConfiguration.certId → PacketTransportConfig.tlsConfigID → CampusConfigPackageRevisionDto`).

   Cite every aggregation with a file path.

7. **Key Design Decisions**: JSON content storage, polymorphism, multi-tenancy (e.g., ADOM-scoping), soft deletes, audit columns, etc.

Be thorough on sections 5 and 6 — reverse references and aggregation patterns are the most useful information for developers trying to understand how this module's data connects to the rest of the system.
