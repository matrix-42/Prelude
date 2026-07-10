// Registers @testing-library/jest-dom's DOM matchers on Vitest's `expect`
// and augments its Assertion types (the `/vitest` entry). Included in the
// root tsconfig via **/*.ts, so the type augmentation applies project-wide.
import '@testing-library/jest-dom/vitest';
