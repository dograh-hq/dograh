import { cn } from "@/lib/utils";

export function BrandLogo({
  className,
  inverse = false,
  mark = false,
}: {
  className?: string;
  inverse?: boolean;
  mark?: boolean;
}) {
  if (mark) {
    return (
      <img
        src="/qelvion-mark.png"
        alt="QELVION"
        className={cn("w-auto select-none", className)}
      />
    );
  }

  if (inverse) {
    return (
      <img
        src="/qelvion-logo-inverse.png"
        alt="QELVION"
        className={cn("w-auto select-none", className)}
      />
    );
  }

  return (
    <>
      <img
        src="/qelvion-logo.png"
        alt="QELVION"
        className={cn("block w-auto select-none dark:hidden", className)}
      />

      <img
        src="/qelvion-logo-inverse.png"
        alt="QELVION"
        className={cn("hidden w-auto select-none dark:block", className)}
      />
    </>
  );
}
