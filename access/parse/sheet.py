import enum
from dataclasses import dataclass, field
from typing import Optional
import re

class SpreadsheetUpdateType(str, enum.Enum):
    IN_SERVICE = "In service"
    INVESTIGATING = "Investigating"
    OUT_OF_SERVICE = "Out of Service"
    PARTS_WAITING = "Parts on Order"
    VENDOR_WAITING = "Pending Vendor"

def work_order_validation(wo:str|None):
    """ Remove "NO WO" and other invalid values from a work order string """
    if wo is None:
        return None
    if " " in wo.strip():
        return None

    wot_match = re.search(r"^(WOT\d{7})$", wo)
    if not wot_match:
        return None
    return wo

def validate_ticket_number(ticket_number:str) -> bool:
    """ Function for general consumption that returns validation results as booleans """
    return work_order_validation(ticket_number) is not None

def extract_valid_work_orders(wo: str| None) -> list:
    valid_tickets = []
    for part in re.split(r"[- ]+", wo):
        if work_order_validation(part):
            valid_tickets.append(part)
    return valid_tickets


@dataclass
class DiffEntry:
    building: Optional[str]
    id_number: str
    discriminator: str
    floors: str
    status: str
    notes: Optional[str] = None
    tickets: Optional[list[str]] = None

    def __post_init__(self):
        if self.tickets is not None:
            self.tickets = [work_order_validation(t) for t in self.tickets if t is not None]

    @staticmethod
    def is_status_value(value:str):
        options = [
            "In service",
            "Investigating",
            "Out of Service",
            "Parts on Order",
            "Pending Vendor"
        ]
        return value in options


    @classmethod
    def from_diff_list(cls, diff_list:list):
        if len(diff_list) < 4:
            raise ValueError(f"diff list too short: {diff_list}")
        
        status_index = [cls.is_status_value(v) for v in diff_list].index(True)

        if status_index == 3:
            diff_list.insert(0, None)
            status_index += 1
        elif status_index not in (3,4):
            raise ValueError(f"encountered unforeseen index of status value: {status_index}")

        # the list should now be normalized to a known length, at least up to the status field
        end_index = len(diff_list) - 1
        extra_field_count = end_index - status_index
        if extra_field_count == 0:
            # no comments or WO #s
            pass
        elif extra_field_count == 1:
            # comments
            pass
        elif extra_field_count == 2:
            # comments and WOs (potentially multiple)
            # convert the, potentially multiple, work orders to a list
            diff_list[status_index+2] = extract_valid_work_orders(diff_list[status_index+2])
        

        return cls(*diff_list)
            

@dataclass
class SpreadsheetDiff:
    # this is a dict storing the from/to change entries, keyed by line number
    by_line:dict = field(default_factory=dict)

    @classmethod
    def from_lines(cls, lines: list):
        spreadsheet = {}
        for line in lines:
            info = split_on_gaps(line, gap_size=2)

            change = info[0].replace("(", "").replace(")", "")
            if change == "changed":
                change = "from"
            line_num = info[1]   
            diffentry = DiffEntry.from_diff_list(info[2:])
            if spreadsheet.get(str(line_num)) is None:
                spreadsheet[str(line_num)] = {
                    change: diffentry
                }
            else:
                spreadsheet[str(line_num)][change] = diffentry

        return cls(spreadsheet)

    def __iter__(self):
        yield from self.by_line.values()

    def __len__(self):
        return len(self.by_line.values())



@dataclass
class SpreadsheetStatus:
    elevator_id: str
    status_type: SpreadsheetUpdateType
    ticket_refs: list[str]
    comment: Optional[str] = None

    @classmethod
    def from_diff(cls, diff:dict):
        last = diff.get("from")
        current = diff.get("into")

        ticket_nums = current.tickets or last.tickets

        status = current.status
        notes = current.notes

        # detect "in service, but" in notes
        if notes and notes.strip().lower().startswith("in service"):
            status = SpreadsheetUpdateType.IN_SERVICE

            notes = current.status.value + " " + current.notes

        return cls(current.id_number, status, ticket_nums, notes)


def split_on_gaps(value:str, gap_size=3) -> list:
    """Split a string on gaps larger than a certain size

    Args:
        input (str): the input string to split
        gap_size (int, optional): the size of the gap, in spaces/chars, to count for a split. Defaults to 3.

    Returns:
        list: the elements in the list split by the desired delimiter
    """
    roughsplit = value.split(" " * gap_size)
    return [i.strip() for i in roughsplit if i.strip() != '']