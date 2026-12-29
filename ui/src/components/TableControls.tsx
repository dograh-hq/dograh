import { ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight } from "lucide-react";
import { useRouter, useSearchParams } from "next/navigation";

import { Button } from "@/components/ui/button";
import { TableHead } from "@/components/ui/table";
import { uiText } from "@/lib/uiText";
import { cn } from "@/lib/utils";

export function SortableTableHead({ children, order, onSort, className }: {
    children: string;
    className?: string;
    order?: "asc" | "desc";
    onSort?: () => void;
}) {
    const Icon = order === "asc" ? ArrowUp : order === "desc" ? ArrowDown : ArrowUpDown;
    return (
        <TableHead className={cn(onSort && "p-0", className)} aria-sort={order && (order === "asc" ? "ascending" : "descending")}>
            {onSort ? (
                <button type="button" className="flex h-12 w-full cursor-pointer items-center gap-1 whitespace-nowrap px-4 hover:bg-muted/50 hover:text-foreground" onClick={onSort}>
                    {children}
                    <Icon aria-hidden className="h-4 w-4" />
                </button>
            ) : children}
        </TableHead>
    );
}

export function TablePagination({ currentPage, totalPages, onPageChange }: {
    currentPage: number;
    totalPages: number;
    onPageChange: (page: number) => void;
}) {
    if (totalPages <= 1) return null;

    return (
        <div className="flex items-center justify-between mt-6">
            <p className="text-sm text-muted-foreground">
                {uiText("Page")} {currentPage} {uiText("of")} {totalPages}
            </p>
            <div className="flex gap-2">
                <Button
                    variant="outline"
                    size="sm"
                    onClick={() => onPageChange(currentPage - 1)}
                    disabled={currentPage === 1}
                >
                    <ChevronLeft className="h-4 w-4" />
                    {uiText("Previous")}
                </Button>
                <Button
                    variant="outline"
                    size="sm"
                    onClick={() => onPageChange(currentPage + 1)}
                    disabled={currentPage === totalPages}
                >
                    {uiText("Next")}
                    <ChevronRight className="h-4 w-4" />
                </Button>
            </div>
        </div>
    );
}

export const TABLE_PAGE_SIZE = 50;

export function useTableControls<Field extends string>(
    path: string,
    fields: readonly Field[],
    prefix = "",
    totalPages?: number,
) {
    const params = useSearchParams();
    const router = useRouter();
    const requested = Number(params.get(prefix + "page"));
    const validPage = Number.isInteger(requested) && requested > 0 && requested <= 2147483647;
    const page = Math.min(validPage ? requested : 1, Math.max(1, totalPages ?? Infinity));
    const sortBy = fields.find(field => field === params.get(prefix + "sort_by")) ?? fields[0];
    const sortOrder: "asc" | "desc" = params.get(prefix + "sort_order") === "asc" ? "asc" : "desc";

    function changePage(nextPage: number, sort?: Field) {
        const query = new URLSearchParams(params);
        query.set(prefix + "page", String(nextPage));
        if (sort) {
            const ascending = sort === sortBy ? sortOrder === "desc" : sort === "name" || sort === "state";
            query.set(prefix + "sort_by", sort);
            query.set(prefix + "sort_order", ascending ? "asc" : "desc");
        }
        router.replace(`${path}?${query}`, { scroll: false });
    }

    function sortableHeader(field: Field, label: string) {
        return (
            <SortableTableHead order={sortBy === field ? sortOrder : undefined} onSort={() => changePage(1, field)}>
                {label}
            </SortableTableHead>
        );
    }

    return { page, sortBy, sortOrder, changePage, sortableHeader } as const;
}
