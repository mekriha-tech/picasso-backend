def compute_badge(listing_type: str, status: str, sold: bool) -> str:
    """PRD §5's badge mapping. A sale outranks the listing type: rule 20 puts a sold work on
    display, and should a row ever disagree, it must still not read as buyable."""
    if sold or status == "sold":
        return "Sold"
    if listing_type == "auction":
        return "Live Auction"
    if listing_type == "sale":
        return "For Sale"
    return "On Display"
