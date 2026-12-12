from .availability import available_by_medicine_and_branch
from .models import BranchStock, Medicine, PharmacyBranch


def find_medicines(query):
    # SQLite's case-insensitive LIKE does not fold Cyrillic characters.
    normalized_query = query.casefold()
    medicines = [
        medicine for medicine in Medicine.objects.order_by("name", "strength", "code")
        if normalized_query in medicine.name.casefold()
    ]
    if not medicines:
        return []

    branches = list(PharmacyBranch.objects.order_by("code"))
    stocks = BranchStock.objects.filter(batch__medicine_id__in=[medicine.pk for medicine in medicines])
    availability = available_by_medicine_and_branch(stocks)

    return [
        {
            "medicine": medicine,
            "branches": [
                {"branch": branch, "quantity": availability[medicine.pk, branch.pk]}
                for branch in branches
            ],
        }
        for medicine in medicines
    ]
