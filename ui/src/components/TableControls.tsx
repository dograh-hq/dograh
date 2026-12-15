import { ArrowDown, ArrowUp, ArrowUpDown, ChevronLeft, ChevronRight } from "lucide-react";

import { Button } from "@/components/ui/button";
import { TableHead } from "@/components/ui/table";

export function SortableTableHead({ children, order, onSort }: {
    children: string;
    order?: "asc" | "desc";
    onSort?: () => void;
}) {
    const Icon = order === "asc" ? ArrowUp : order === "desc" ? ArrowDown : ArrowUpDown;
    return (
        <TableHead aria-sort={order && (order === "asc" ? "ascending" : "descending")}>
            {onSort ? (
                <button type="button" className="flex items-center gap-1 hover:text-foreground" onClick={onSort}>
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
                Page {currentPage} of {totalPages}
            </p>
            <div className="flex gap-2">
                <Button
                    variant="outline"
                    size="sm"
                    onClick={() => onPageChange(currentPage - 1)}
                    disabled={currentPage === 1}
                >
                    <ChevronLeft className="h-4 w-4" />
                    Previous
                </Button>
                <Button
                    variant="outline"
                    size="sm"
                    onClick={() => onPageChange(currentPage + 1)}
                    disabled={currentPage === totalPages}
                >
                    Next
                    <ChevronRight className="h-4 w-4" />
                </Button>
            </div>
        </div>
    );
}
