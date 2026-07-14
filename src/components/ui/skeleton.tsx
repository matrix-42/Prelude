/**
 * Vendored from vercel/ai-chatbot components/ui/skeleton.tsx
 * (Apache-2.0, https://github.com/vercel/ai-chatbot). Modification:
 * `rounded-xl` -> `rounded-lg` to match this design system's radii.
 */
import { cn } from '@/lib/utils';

function Skeleton({ className, ...props }: React.ComponentProps<'div'>) {
  return (
    <div
      data-slot="skeleton"
      className={cn('animate-pulse rounded-lg bg-muted', className)}
      {...props}
    />
  );
}

export { Skeleton };
