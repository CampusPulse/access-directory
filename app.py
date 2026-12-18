import os
import io
import subprocess
from dateutil import parser
from enum import Enum
from flask import Flask, render_template, request, redirect, abort, url_for, make_response, session, jsonify
import logging
from werkzeug.utils import secure_filename
from werkzeug.exceptions import HTTPException
import hashlib
import re
from functools import wraps
from random import shuffle
import json
from PIL import Image as PilImage
from relative_datetime import DateTimeUtils
from PIL.ExifTags import TAGS as EXIF_TAGS, Base as ExifBase, GPSTAGS, GPS, IFD
from datetime import datetime, timezone
from sqlalchemy import and_
from db import (
    db,
    func,
    text,
    inspect,
    ShelterType,
    ButtonActivation,
    MountSurface,
    MountStyle,
    PowerSource,
    Building,
    Location,
    AccessPoint,
    DoorButton,
    Elevator,
    AccessPointReports,
    AccessPointConcordances,
    Report,
    Status,
    Image,
    Tag,
    AccessPointTag,
    ImageAccessPointRelation,
    Feedback,
    StatusType
)
from flask_migrate import Migrate, stamp, upgrade
from flask_cors import CORS, cross_origin
from s3 import S3Bucket
from typing import Optional, Union
import shutil
import pandas as pd
import json_log_formatter
from pathlib import Path
from dotenv import load_dotenv
from helpers import floor_to_integer, RoomNumber, integer_to_floor, MapLocation, ServiceNowStatus, ServiceNowUpdateType
from access.parse.sheet import SpreadsheetDiff, SpreadsheetStatus, SpreadsheetUpdateType, validate_ticket_number
from urllib.parse import quote_plus, urlencode
from authlib.integrations.flask_client import OAuth
from openai import OpenAI
from config import DefaultConfig
from auth0service import is_auth_configured, save_user_details, check_for_admin_role, get_logged_in_user_id, get_logged_in_user, get_logged_in_user_info

from access.search import searchAccessPoints as coreSearchAccessPoints

app = Flask(__name__)
CORS(app,origins=["*" if app.config["DEBUG"] else "https://*.campuspulse.app"], allow_headers=[
    "Accept", "Authorization", "Content-Type"])

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# loading variables from .env file
load_dotenv("compose.env")


logging.info("Starting up...")

app.config.from_object(DefaultConfig())


if app.config["JSON_LOGS"] is True:
    formatter = json_log_formatter.JSONFormatter()
    json_handler = logging.StreamHandler()
    json_handler.setFormatter(formatter)
    logger.addHandler(json_handler)

logging.info("Starting up...")

git_cmd = ["git", "rev-parse", "--short", "HEAD"]
app.config["GIT_REVISION"] = subprocess.check_output(git_cmd).decode("utf-8").rstrip()

if is_auth_configured():
    # Auth Setup
    app.secret_key = os.environ.get("CPACCESS_SECRET_KEY")

    oauth = OAuth(app)

    oauth.register(
        "auth0",
        client_id=os.environ.get("AUTH0_CLIENT_ID"),
        client_secret=os.environ.get("AUTH0_CLIENT_SECRET"),
        client_kwargs={
            "scope": "openid profile email",
        },
        server_metadata_url=f'https://{os.environ.get("AUTH0_DOMAIN")}/.well-known/openid-configuration',
    )

    logging.info("Auth Initialized")

else:
    logging.info("Auth configuration not available due to missing variables. Ensure all of AUTH0_DOMAIN, CPACCESS_SECRET_KEY, AUTH0_CLIENT_ID, AUTH0_CLIENT_SECRET are present")
    logging.info("To use admin mode features without configuring, run in debug mode.")

    if app.debug:
        logging.info("You are currently in debug mode")


# Make sure your OPENAI_API_KEY is in your environment variables
gptClient = None
if os.environ.get("OPENAI_API_KEY"):
    gptClient = OpenAI(api_key=os.environ.get("OPENAI_API_KEY"))


logging.info(f"Connecting to S3 Bucket {os.environ.get('BUCKET_NAME')}")

s3_bucket = S3Bucket(
    os.environ.get("BUCKET_NAME"),
    os.environ.get("S3_KEY"),
    os.environ.get("S3_SECRET"),
    os.environ.get("S3_URL"),
)

app.config["SQLALCHEMY_DATABASE_URI"] = (
    f'postgresql://{os.environ.get("DBUSER")}:{os.environ.get("DBPWD")}@{os.environ.get("DBHOST")}:{os.environ.get("DBPORT", "5432")}/{os.environ.get("DBNAME")}'
)

logging.info(f"Connecting to DB {os.environ.get('DBNAME')}")
db.init_app(app)

migrate = Migrate(app, db)

with app.app_context():
    # detect if database is empty
    # if so create and stamp it
    insp = inspect(db.engine)
    if not insp.get_table_names():
        logger.info("No database tables found. Creating Database")
        db.create_all()
        stamp(directory="migrations")
    else:
        # if database wasnt empty, attempt to upgrade the db
        # This should do nothing if its already up to date
        logger.info("Checking for database schema upgrades...")
        upgrade(directory="migrations")

########################
#
# region Helpers
#
########################

class ImageType(Enum):
    THUMB = "thumb"
    RESIZED = "resized"
    ORIGINAL = "original"

def get_latest_naming_version():
    return 1

def path_for_image(file_hash:str, image_type: ImageType, naming_version=0) -> str:
    if file_hash is None:
        return None

    if naming_version == 0:
        return file_hash
    elif naming_version == 1:
        return f"{file_hash}_{image_type.value}.jpg"


def lookup_access_point_for_concordance_id(session, identifier:str):
    concordance = session.query(AccessPointConcordances).filter(AccessPointConcordances.identifier == identifier).first()
    if concordance:
        return concordance.access_point


def get_item_status(item: Union[AccessPoint, int]):
    """Fetch the most recent status for the provided item.

    Args:
        item (Union[AccessPoint, int]): The item (in this case AccessPoint) to fetch status for (or its integer ID)

    Returns:
        Status: the status of the access point, or None if none were found
    """
    item_id = item.id if isinstance(item, AccessPoint) else item
    status = db.session.execute(
        db.select(Status)
        .join(AccessPointReports, AccessPointReports.report_id == Status.report_id)
        .where(AccessPointReports.access_point_id == item_id)
        .order_by(Status.timestamp.desc())
    ).scalars().first()
    
    return status

def get_item_report(item:Union[AccessPoint, int]):
    """Fetch the latest report for the provided item.

    While you can get this using get_item_status and accessing it through the associated report,
    that method can miss scenarios where a report has been created but there is no status yet
    This can happen when associating a ticket before any email has come in yet.

    Args:
        item (Union[AccessPoint, int]): The item (in this case AccessPoint) to fetch the report for (or its integer ID)

    Returns:
        Report: the report of the access point, or None if none were found
    """
    item_id = item.id if isinstance(item, AccessPoint) else item
    report = db.session.execute(
        db.select(Report)
        .join(AccessPointReports, AccessPointReports.report_id == Report.id)
        .where(AccessPointReports.access_point_id == item_id)
        .order_by(Report.id.desc())
    ).scalars().first()
    
    return report

def get_statuses_for_report(database, report:Union[Report, int]):
    report_id = report.id if isinstance(report, Report) else report

    return database.session.execute(
        database.select(Status)
        .join(AccessPointReports, AccessPointReports.report_id == Status.report_id)
        .where(AccessPointReports.report_id == report_id)
    ).scalars()

def report_has_fix(database, report:Union[Report, int]):
    """ Determine if the given report has have a linked "FIXED" status anywhere in it.
    
    This is used to guide separation of reports without relying on time ordering since many status timestamps are generated by the system or things may arrive out of order
    """

    statuses = get_statuses_for_report(database, report)

    return any([s.status_type == StatusType.FIXED for s in statuses])


def find_report_by_ticket(database, ticket_number:str|None):
    """ This attempts to look up a report by ticket number or create one if it doesnt exist.
    
    It cannot deduplicate reports without a ticket number so that is out of scope and will return None for downstream processing to handle with more information

    """

    report = None
    if ticket_number is None:
        return None
    
    if not validate_ticket_number(ticket_number):
        raise ValueError(f"Invalid Ticket Number {ticket_number}")

    report = database.session.execute(
        database.select(Report).where(Report.ref == ticket_number)
    ).scalar()

    if report is None:
        # create new report and status
        report = Report(
            ref=ticket_number
        )

    database.session.add(report)
    database.session.flush()
    return report


def link_ticket_to_access_point(database, ticket_id, access_point_id:int) -> tuple[AccessPointReports, Report]:
    report = find_report_by_ticket(db, ticket_id)

    return link_report_to_access_point(database, report, access_point_id)


def link_report_to_access_point(database, report:Report, access_point_id:int) -> tuple[AccessPointReports, Report]:

    if report is None:
        # attempt to look up the most recent (sorted by id) report for this access point
        # purpose: attempt to deduplicate the reports coming in with no ticket numbers
        found_report = get_item_report(access_point_id)
        # since we havent been given a ticket number, we can reuse it if:        
        # - the found one also has no ticket number
        # - the report we found does not have a linked "FIXED" status anywhere in it
        if found_report is not None and found_report.ref is None and not report_has_fix(database, found_report):
            report = found_report
        else:
            report = Report()
            database.session.add(report)
            database.session.flush()


    association = database.session.execute(
        database.select(AccessPointReports)
        .where(AccessPointReports.report_id == report.id, AccessPointReports.access_point_id == access_point_id )
    ).scalar()

    if association is None:
        # create new association
        association = AccessPointReports(
            report_id=report.id,
            access_point_id=access_point_id
        )
        database.session.add(association)
    return association, report

def make_unique_status(
    database,
    report: Report,
    status_text:str,
    category: StatusType,
    note_text: str,
    timestamp: datetime | None = None
):
    
    status_update = database.session.execute(
        database.select(Status)
        .where(
            Status.report_id == report.id,
            Status.status == status_text,
            Status.status_type == category,
            Status.notes == note_text)
    ).scalar()

    if status_update is None:
    
        status_update = Status(
            report = report,
            status = status_text,
            status_type = category,
            timestamp = timestamp or database.func.now(),
            notes = note_text
        )
        database.session.add(status_update)
    return status_update


def access_point_json(access_point: AccessPoint):
    """
    Create a JSON object for a access_point
    """
    image_data = db.session.execute(
        db.select(Image)
        .join(ImageAccessPointRelation, Image.id == ImageAccessPointRelation.image_id)
        .where(ImageAccessPointRelation.access_point_id == access_point.id)
        .order_by(ImageAccessPointRelation.ordering)
    ).scalars()
    images = [image_json(i) for i in image_data]
    thumbnail = get_item_thumbnail(access_point)
    naming_version = thumbnail.naming_version if thumbnail is not None else None
    thumbnail = thumbnail.fullsizehash if thumbnail is not None else None
    thumbnail = s3_bucket.get_file_s3(path_for_image(thumbnail, ImageType.THUMB, naming_version=naming_version))

    rn = RoomNumber(access_point.location.floor_number, access_point.location.room_number)

    status = get_item_status(access_point)
    status_style = None
    statusUpdated = "No Data"
    if status is None:
        status_style = statusDataToStyle(StatusType.UNKNOWN, "No Data")
    else:
        status_style = statusDataToStyle(status.status_type, status.status, f"Ticket Number: {status.report.ref}")
        relative_time, direction = DateTimeUtils.relative_datetime(status.timestamp.astimezone())
        statusUpdated = relative_time + " ago" if direction == "past" else " from now"

    # TODO: use marshmallow to serialize
    base_data = {
        "id": access_point.id,
        "thumbnail_ref": access_point.thumbnail_ref or "",
        "building_name": access_point.location.building.name,
        "room": access_point.location.room_number,
        "floor": access_point.location.floor_number,
        "notes": access_point.remarks,
        "active": "checked" if access_point.active else "unchecked",
        "status": status_style,
        "status_updated": statusUpdated,
        "images": images,
        "tags": getTags(access_point.id)
    }

    if thumbnail is not None:
        base_data.update({"thumbnail": thumbnail})
    if access_point.location.nickname is not None:
        base_data.update({"location_nick": access_point.location.nickname})

    if access_point.location.additional_info is not None:
        base_data.update({"location_info": access_point.location.additional_info})

    if access_point.location.latitude is not None and access_point.location.longitude:
        base_data.update({"coordinates": MapLocation.to_string(access_point.location.latitude, access_point.location.longitude)})

    if isinstance(access_point, Elevator):
        title = access_point.location.building.human_name()
        title += f" - "
        title += access_point.location.human_name()

        base_data.update(
            {
                "title": title,
                "room": rn.to_string(),
                "door_count": access_point.door_count,
                "descriptor": "elevator",
                "report_url": f"https://report.campuspulse.app/elevator?room={rn.to_string()}+{access_point.location.nickname}&campuspulse_id={access_point.id}&building={access_point.location.building.number}:{access_point.location.building.human_name()}"
            }
        )

        if access_point.floor_min != access_point.floor_max:
            base_data.update({ 
                "floor": f"{integer_to_floor(access_point.floor_min)} to {integer_to_floor(access_point.floor_max)}",
            })
    elif isinstance(access_point, DoorButton):

        # TODO: Decide title
        # title = access_point.location.building.human_name()
        # title += f" - "
        # title += access_point.location.human_name()\

        base_data.update(
            {
                # "title": title,
                "room": rn.to_string(),
                "shelter": access_point.shelter,
                "activation": access_point.activation,
                "mount_surface": access_point.mount_surface,
                "mount_style": access_point.mount_style,
                "powered_by": access_point.powered_by,
                "descriptor": "button",
                "report_url": f"https://report.campuspulse.app/button?room={rn.to_string()}+{access_point.location.nickname}&campuspulse_id={access_point.id}&building={access_point.location.building.number}:{access_point.location.building.human_name()}"#&floor={}
            }
        )

    return base_data

def access_point_admin_json(access_point: AccessPoint):

    status = get_item_status(access_point)
    report = get_item_report(access_point)
    
    formfielddata = formFieldData()

    # TODO: use marshmallow to serialize
    admin_data = {
        "status_ticket_number": (status.report.ref or "No Ticket") if status else "No Status",
        "status_report_id": status.report.id if status and status.report else "None",
        "report_id": report.id if report else "None",
        **formfielddata
    }

    return admin_data

def formFieldData():

    status_categories = {i.name: i.value for i in StatusType}
    shelter_categories = {i.name: i.value for i in ShelterType}
    activation_categories = {i.name: i.value for i in ButtonActivation}
    surface_categories = {i.name: i.value for i in MountSurface}
    mount_categories = {i.name: i.value for i in MountStyle}
    power_categories = {i.name: i.value for i in PowerSource}
    return {
        "categories": {
            "status": status_categories,
            "shelter": shelter_categories,
            "activation": activation_categories,
            "surface": surface_categories,
            "mount": mount_categories,
            "power": power_categories,
        }
    }

def map_features_geojson(access_point: AccessPoint):
    """
    Creates a geojson for map feature
    """
    status = get_item_status(access_point)

    if status is None:
        status = (StatusType.UNKNOWN, "No Data")
    else: 
        status = status.statusInfo()
    # TODO: use marshmallow to serialize
    base_data = {
        "type": "Feature",
        "properties":{
            "id": access_point.id,
            "building_name": access_point.location.building.name,
            "room": access_point.location.room_number,
            "status": status[0].name,
        },
        "geometry":{
            "coordinates": MapLocation.to_long_lat(access_point.location.latitude, access_point.location.longitude),
            "type": "Point"
        }
    }

    return base_data


def feedback_json(feedback: Feedback):
    """
    Create a JSON object for Feedback
    """
    feedback = feedback[0]
    fb_dt = parser.parse(feedback.time)

    relative_time, direction = DateTimeUtils.relative_datetime(fb_dt)

    return {
        "id": feedback.feedback_id,
        "access_point_id": feedback.access_point_id,
        "notes": feedback.notes,
        "contact": feedback.contact,
        "approxtime": relative_time + " ago" if direction == "past" else " from now",
        "exacttime": fb_dt,
    }


def tag_json(tag: Tag):
    """
    Create a JSON object for a tag
    """
    return {"name": tag.name, "description": tag.description}


def image_json(image: Image):
    """
    Create a JSON object for an image
    """

    out = {
        "imgurl": s3_bucket.get_file_s3(path_for_image(image.fullsizehash, ImageType.RESIZED, naming_version=image.naming_version)),
        "caption": image.caption or "",
        "alttext": image.alttext or "",
        "attribution": image.attribution or "Anonymous",
        "datecreated": image.datecreated,
        "id": image.id,
    }
    if image.fullsizehash != None:
        out["fullsizeimage"] = s3_bucket.get_file_s3(path_for_image(image.fullsizehash, ImageType.ORIGINAL, naming_version=image.naming_version))
    return out


def crop_center(pil_img, crop_width, crop_height):
    """
    Crop a given image to a centered square
    """
    img_width, img_height = pil_img.size
    return pil_img.crop(
        (
            (img_width - crop_width) // 2,
            (img_height - crop_height) // 2,
            (img_width + crop_width) // 2,
            (img_height + crop_height) // 2,
        )
    )


def limit_height(pil_img, height_limit):
    """
    Scale an image such that the height is equal to the height limit and the aspect ratio remains the same
    """
    # scale width proportionally to height
    width = (pil_img.width * height_limit) // pil_img.height
    (width, height) = (width, height_limit)
    # set new dimensions
    return pil_img.resize((width, height))


def searchAccessPoints(query):
    """
    Search all access points given query
    """
    return list(
        map(
            access_point_json,
            coreSearchAccessPoints(query)
        )
    )


def getAccessPointsPaginated(page_num):
    """
    Get access points in list, paginated
    """
    return list(
        map(
            access_point_json,
            db.session.execute(
                db.select(AccessPoint)
                .join(Location, AccessPoint.location_id == Location.id)
                .join(Building, Location.building_id == Building.id)
                .where(AccessPoint.active)
                .order_by(Building.name.asc(), Location.nickname.asc())
                .offset(page_num * app.config["ITEMSPERPAGE"])
                .limit(app.config["ITEMSPERPAGE"])
            ).scalars(),
        )
    )


def getAllAccessPoints():
    """
    Get all access points
    """
    return list(
        map(
            access_point_json,
            db.paginate(
                db.select(AccessPoint).order_by(AccessPoint.id.asc()),
                per_page=200,
            ).items,
        )
    )


def getAllBuildings():
    """
    Get all buildings
    """
    b = db.session.execute(db.select(Building).order_by(Building.id.asc())).scalars()
    return list(b)


def getAllTags():
    """
    Get all tags
    """
    return list(db.session.execute(db.select(Tag)).scalars())


def getAccessPointFeedback(access_point_id):
    """
    Get Feedback for a AccessPoint
    """
    return list(
        map(
            feedback_json,
            db.session.execute(
                db.select(Feedback).where(Feedback.access_point_id == access_point_id)
            ),
        )
    )


"""
Get all tags
"""


def getAllTags():
    return list(db.session.execute(db.select(Tag.name)).scalars())


def getTagDetails(name):
    """
    Get Tag details
    """
    return tag_json(
        db.session.execute(db.select(Tag).where(Tag.name == name)).scalar_one()
    )


def export_database(dir, public):
    """
    Exports database tables to CSV files
    Stores in provided directory
    Not currently used/tested
    """
    if public:
        access_point_select = db.select(
            AccessPoint.id,
            AccessPoint.notes,
            AccessPoint.remarks,
            AccessPoint.year,
            AccessPoint.location,
            AccessPoint.spotify,
        ).order_by(AccessPoint.id.asc())
    else:
        access_point_select = db.select(
            AccessPoint.id,
            AccessPoint.title,
            AccessPoint.private_notes,
            AccessPoint.notes,
            AccessPoint.remarks,
            AccessPoint.year,
            AccessPoint.location,
            AccessPoint.spotify,
        ).order_by(AccessPoint.id.asc())

        feedback_select = db.select(Feedback).order_by(Feedback.feedback_id.asc())
        feedback_df = pd.read_sql(feedback_select, db.engine)
        feedback_df.to_csv(dir + "feedback.csv")

    access_points_df = pd.read_sql(access_point_select, db.engine)

    access_points_df["tags"] = access_points_df.apply(
        lambda x: getTags(x["id"]), axis=1
    )
    images_select = (
        db.select(
            Image.id, Image.caption, Image.alttext, Image.attribution, Image.datecreated
        )
        .join(
            ImageAccessPointRelation, ImageAccessPointRelation.image_id == Image.id
        )
        .where(ImageAccessPointRelation.ordering != 0)
        .order_by(Image.id.asc())
    )

    images_df = pd.read_sql(images_select, db.engine)

    if not Path(dir).exists():
        Path(dir).mkdir()

    access_points_df.to_csv(dir + "access_points.csv")
    images_df.to_csv(dir + "images.csv")


def export_images(path):
    """
    Exports images to <path>/images
    """
    access_points = db.session.execute(
        db.select(AccessPoint).order_by(AccessPoint.id.asc())
    ).scalars()

    for m in access_points:
        # TODO: migrate this to download the images
        images = db.session.execute(
            db.select(Image)
            .join(
                ImageAccessPointRelation, ImageAccessPointRelation.image_id == Image.id
            )
            .where(ImageAccessPointRelation.access_point_id == m.id)
            .filter(ImageAccessPointRelation.ordering != 0)
        ).scalars()

        basepath = path + "images/" + str(m.id) + "/"

        if not Path(basepath).exists():
            Path(basepath).mkdir()

        for i in images:
            s3_bucket.get_file(i.fullsizehash, basepath + str(i.ordering) + ".jpg")


def getAccessPoint(id, is_admin=False):
    """
    Get access point details
    """
    access_point = db.session.execute(
        db.select(AccessPoint).where(AccessPoint.id == id)
    ).scalar()

    if access_point == None:
        logging.warning("DB Response was None")
        logging.warning(f"ID was '{id}'")
        return None

    accessPointInfo = access_point_json(access_point)
    if is_admin:
        accessPointInfo.update(access_point_admin_json(access_point))
    logging.debug(accessPointInfo)
    return accessPointInfo


def checkYearExists(year):
    if not year.isdigit():
        return False

    integer_pattern = r"^[+-]?\d+$"

    # Use re.match to check if the variable matches the integer pattern
    if not re.match(integer_pattern, year):
        return False

    return True


def checkAccessPointExists(id):
    # Check id is not bad
    if not id.isdigit():
        return False

    return (
        db.session.execute(db.select(AccessPoint).where(AccessPoint.id == id)).scalar()
        != None
    )


def getAccessPointsTagged(tag):
    """
    Get all access points with given tag
    """
    return list(
        map(
            access_point_json,
            db.session.execute(
                db.select(AccessPoint)
                .select_from(AccessPointTag)
                .join(Tag, AccessPointTag.tag_id == Tag.id)
                .join(AccessPoint, AccessPoint.id == AccessPointTag.access_point_id)
                .where(Tag.name == tag)
            ).scalars(),
        )
    )


def getTags(access_point_id=None):
    """
    Get all tags / Get all tags on certain access point
    (logic based on whether access_point_id is passed in)
    """
    if access_point_id == None:
        return db.session.execute(db.select(Tag.name)).scalars()
    else:
        return list(
            db.session.execute(
                db.select(Tag.name)
                .join(AccessPointTag, AccessPointTag.tag_id == Tag.id)
                .where(AccessPointTag.access_point_id == access_point_id)
            ).scalars()
        )


def getRandomImages(count):
    """
    Get a random assortment of images from DB, excluding thumbnails
    """
    images = list(
        map(
            image_json,
            db.session.execute(
                db.select(Image)
                .join(
                    ImageAccessPointRelation, ImageAccessPointRelation.image_id == Image.id
                )
                .where(ImageAccessPointRelation.ordering != 0)
                .order_by(func.random())
                .limit(count)
            ).scalars(),
        )
    )
    shuffle(images)
    return images


def detachAllImagesFromItem(item_id: int, keep_files=False):
    """De-associates or deletes all images from the database given the id of the item to detach from
    If images are used more than once, they are kept, and only the reference is removed. If image has no other references, its deletion is determined by `keep_files` 

    Args:
        item_id (int): the id of the item to remove the images from
        keep_files (bool, optional): Whether to keep files when they would otherwise be deleted. Defaults to False.
    """

    image_refs = db.session.execute(
        db.select(ImageAccessPointRelation).where(ImageAccessPointRelation.access_point_id == item_id)
    ).scalars()
    
    for image_ref in image_refs:
        detachImageByRef(image_ref)


def detachImageByID(image_id: int, item_id: int, keep_files=False):
    """De-associates or deletes images from the database given the id of an image and the item to detach it from
    If images are used more than once, they are kept, and only the reference is removed. If image has no other references, its deletion is determined by `keep_files` 

    Args:
        image_id (int): the id of the image to remove
        item_id (int): the id of the item to remove the images from
        keep_files (bool, optional): Whether to keep files when they would otherwise be deleted. Defaults to False.
    """

    image = db.session.execute(
        db.select(Image).where(Image.id == image_id)
    ).scalars().first()

    image_ref = db.session.execute(
        db.select(ImageAccessPointRelation).where(ImageAccessPointRelation.image_id == image_id, ImageAccessPointRelation.access_point_id == item_id )
    ).scalars().first()

    detachImageByRef(image_ref)
    

def detachImageByRef(image_ref, keep_files=False):

    image = image_ref.image

    # check how many total references to this image exist
    total_ref_count = db.session.execute(
        db.select(func.count()).where(
            Image.fullsizehash == image.fullsizehash
        )
    ).scalar()

    #if theres only this one reference, remove all three images from S3 and remove it from the database
    if total_ref_count <= 1:
        s3_bucket.remove_file(path_for_image(image.fullsizehash, ImageType.ORIGINAL, naming_version=image.naming_version))
        s3_bucket.remove_file(path_for_image(image.fullsizehash, ImageType.RESIZED, naming_version=image.naming_version))
        s3_bucket.remove_file(path_for_image(image.fullsizehash, ImageType.THUMB, naming_version=image.naming_version))  

        db.session.delete(image)

    # remove the reference to this image
    db.session.delete(image_ref)


def statusDataToStyle(statustype: StatusType, message:str, context:str=None):
    """return a JSON block of style information for a given status configuration

    Args:
        type (StatusType): The type of status
        message (str): the message to display in the status
        hovertext (str, optional): Text to display on hover. Defaults to None.

    Returns:
        dict: a dict of style info to pass to a template 
    """

    bgcolor = "#b3b3b3" # default gray
    textcolor = "#000"
    border = True
    bordercolor = "#000"

    if statustype == StatusType.BROKEN:
        bgcolor = "#ff4d4d" #65% red
        # textcolor = ""
        border = False
    elif statustype == StatusType.IN_PROGRESS:
        bgcolor = "yellow"
        # textcolor = ""
        border = False
    elif statustype == StatusType.FIXED:
        bgcolor = "green"
        textcolor = "#fff"
        border = False
    elif statustype == StatusType.VERIFIED:
        bgcolor = "#6666ff" #70% blue
        textcolor = "#fff"
        border = False

    data = {
        "text_color": textcolor,
        "background_color": bgcolor,
        "border": border,
        "message": message
    }

    if border:
        data.update({
            "border_color": bordercolor
        })
    if context is not None:
        data.update({
            "title": context
        })

    return data
    


########################
#
# region Pages
#
########################


@app.route("/")
def home():
    return redirect("/catalog", code=302)


@app.route("/about")
def about():
    return render_template("about.html",
        pageTitle="About CampusPulse Access",
        authsession=get_logged_in_user(debug_mode=app.debug),
        is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug))
    )


@app.route("/fmsreport")
def fmsreport():
    return render_template("fmsreport.html",
        pageTitle="Reporting to the RIT Service Center",
        authsession=get_logged_in_user(debug_mode=app.debug),
        is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug))
    )


@app.route("/map")
def map_page():
    return render_template("map.html",
        authsession=get_logged_in_user(debug_mode=app.debug),
        is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug))
        )


@app.route("/catalog")
def catalog():
    query = request.args.get("q")
    page = request.args.get("p")
    if query == None:
        if page is None:
            return render_template(
            "catalog.html",
            authsession=get_logged_in_user(debug_mode=app.debug),
            is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug)),
            q=query,
            page=1,
            accessPoints=getAccessPointsPaginated(0),
            tags=getAllTags(),
        )
        else:
            page = int(page)
            return render_template(
                "paginated.html",
                authsession=get_logged_in_user(debug_mode=app.debug),
                is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug)),
                page=(page+1),
                accessPoints=getAccessPointsPaginated(page)
            )
    else:
        return render_template(
            "filtered.html",
            authsession=get_logged_in_user(debug_mode=app.debug),
            is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug)),
            pageTitle=f"Query - {query}",
            subHeading="Search Query",
            q=query,
            accessPoints=searchAccessPoints(query),
        )


@app.route("/tags?t=<tag>")
@app.route("/tags")
def tags():
    tag = request.args.get("t")
    if tag == None:
        return render_template("404.html"), 404
    else:
        return render_template(
            "filtered.html",
            pageTitle=f"Tag - {tag}",
            subHeading=getTagDetails(tag)["description"],
            accessPoints=getAccessPointsTagged(tag),
        )


"""
Page for specific access point details
"""


@app.route("/access_points/<id>")
def access_point(id):
    if not checkAccessPointExists(id):
        return render_template("404.html"), 404
    
    is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug))
    return render_template(
        "access_point.html", 
        authsession=get_logged_in_user(debug_mode=app.debug),
        is_admin=is_admin,
        accessPointDetails=getAccessPoint(id, is_admin=is_admin)
        
    )
        


########################
#
# region Auth
#
########################

if is_auth_configured():
    @app.route("/callback", methods=["GET", "POST"])
    def callback():
        token = oauth.auth0.authorize_access_token()
        save_user_details(token)
        return redirect("/")


    @app.route("/login")
    def login():
        return oauth.auth0.authorize_redirect(
            redirect_uri=url_for(
                "callback", _external=True, _scheme='http' if os.environ.get("DEBUG") is not None else 'https')
        )


    @app.route("/logout")
    def logout():

        uid = get_logged_in_user_id(debug_mode=app.debug)
        if uid.startswith("debug"):
            return

        session.clear()
        return redirect(
            "https://"
            + os.environ.get("AUTH0_DOMAIN")
            + "/v2/logout?"
            + urlencode(
                {
                    "returnTo": url_for(
                        "home", _external=True, _scheme='http' if os.environ.get("DEBUG") is not None else 'https'),
                    "client_id": os.environ.get("AUTH0_CLIENT_ID"),
                },
                quote_via=quote_plus,
            )
        )


@app.errorhandler(HTTPException)
def not_found(e):
    """
    Worlds most Generic error handler
    """
    app.logger.error(e)
    return render_template("404.html"), 404



########################
#
# region Decorators
#
########################

def debug_only(f):
    @wraps(f)
    def wrapped(**kwargs):
        if app.config["DEBUG"]:
            return f(**kwargs)
        return abort(404)

    return wrapped


def requires_admin(f):
    """Determines if the user has the correct admin permissions for an action 
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        user = get_logged_in_user_id(debug_mode=app.debug)
        is_admin = check_for_admin_role(user)

        if user is None:
            raise Exception("There must be a user signed in to perform this action",
                       400)
        elif not is_admin:
            raise Exception("Authorizing user does not have the correct role to perform this action",
                       401)
        else:
            return f(*args, **kwargs)
    return decorated


########################
#
# region Ingest 
#   (helpers and functions)
########################


@app.route("/email_webhook", methods=["POST"])
def email_webhook():
    webhook_credential = app.config["WEBHOOK_CREDENTIAL"]

    # check to make sure that the POST came from an authorized source (NFSN) and not some random person POSTing stuff to this endpoint
    if request.args.get("token") != webhook_credential:
        return ("Unauthorized", 401)

   

    from_addr = request.form.get("From")
    app.logger.info(from_addr)
    # check to make sure the email is FROM RIT's system

    if not from_addr.endswith("<help@rit.edu>"):
        app.logger.warning("invalid email address - skipping")
        return ("", 200)

    subject = request.form.get("Subject")
    app.logger.info(subject)

    # ensure this is not a ticket about a door button (we dont have those in the DB yet)
    if "WOT" not in subject:
        app.logger.warning("Subject indicates this is not an FMS work order update email - skipping")
        return ("", 200)

    # Log POST fields (headers and body)
    # POST fields: From, To, Subject, Date, and Message-ID
    # The main message body as "Body" (also POST)
    for key, value in request.form.items():
        app.logger.debug(f"POST: {key} => {value}")
    
    html_body = None

    for key, file in request.files.items(multi=True):
        if file.mimetype == 'text/html':
            html_body = file.read()

    if html_body is None:
        app.logger.error("Email sent via webhook did not have an HTML component to the multipart body")
        return ("", 200)

    statusUpdate = ServiceNowStatus.from_email(from_addr, subject, html_body)

    report = db.session.execute(
        db.select(Report).where(Report.ref == statusUpdate.ref)
    ).scalar()

    if report is None:
        # create new report and status
        report = Report(
            ref=statusUpdate.ref
        )

        db.session.add(report)
        db.session.flush()
    
    statusMap = {
        ServiceNowUpdateType.NEW: (StatusType.BROKEN, "Filed"),
        ServiceNowUpdateType.RESOLVED:  (StatusType.FIXED , "Fixed"),
        ServiceNowUpdateType.IN_PROGRESS:  (StatusType.IN_PROGRESS, "In Progress"),
        ServiceNowUpdateType.UNKNOWN:  (StatusType.UNKNOWN, "Unknown")
    }

    status_type, status = statusMap[statusUpdate.status_type]


    statusNotes = ""
    if statusUpdate.comment is not None and statusUpdate.comment != "":
        statusNotes = statusUpdate.comment
    else:
        statusNotes = subject

    # create new status
    statusItem = make_unique_status(db, report, status, status_type, statusNotes, statusUpdate.timestamp)

    db.session.commit()

    return ("", 200)


@app.route("/changedetection_webhook", methods=["POST"])
def changedetection_webhook():
    webhook_credential = os.getenv("WEBHOOK_CREDENTIAL")

    # Security check
    if request.args.get("token") != webhook_credential:
        return ("Unauthorized", 401)

    # ChangeDetection.io typically sends data in the 'content' field or raw body
    # Adjust this based on your ChangeDetection notification settings
    raw_data = request.form.get("content") or request.data.decode("utf-8")
    
    if not raw_data:
        app.logger.warning("No data received in webhook")
        return ("Empty Body", 400)

    app.logger.info("Processing change detection data")

    notif_data = json.loads(raw_data)

    lines = notif_data.get("message").split("\n")
    
    # remove first two and last line, as they are just --- and the name of the thing that changed
    lines = lines[2:-1]

    diff = SpreadsheetDiff.from_lines(lines)

    statusMap = {
        SpreadsheetUpdateType.OUT_OF_SERVICE: (StatusType.BROKEN, "Filed"),
        SpreadsheetUpdateType.IN_SERVICE:  (StatusType.FIXED , "Fixed"),
        SpreadsheetUpdateType.INVESTIGATING:  (StatusType.IN_PROGRESS, "Investigating"),
        SpreadsheetUpdateType.PARTS_WAITING:  (StatusType.IN_PROGRESS, "Waiting for Parts"),
        SpreadsheetUpdateType.VENDOR_WAITING:  (StatusType.IN_PROGRESS, "Waiting for Service")
    }

    for change in diff:
        statusUpdate = SpreadsheetStatus.from_diff(change)

        access_point = lookup_access_point_for_concordance_id(db.session, statusUpdate.elevator_id)
        
        reports = []
        if statusUpdate.ticket_refs is not None:
            for ticket in statusUpdate.ticket_refs:

                report = find_report_by_ticket(db, ticket)
                
                if access_point is not None:
                    association, report = link_report_to_access_point(db, report, access_point.id)
                if report:
                    reports.append(report)

        status_type, status = statusMap[statusUpdate.status_type]

        statusNotes = ""
        if statusUpdate.comment is not None and statusUpdate.comment != "":
            statusNotes = statusUpdate.comment

        # create new status (if unique)
        for report in reports:
            statusItem = make_unique_status(db, report, status, status_type, statusNotes)

        db.session.commit()
    
    app.logger.info(f"Processed {len(diff)} new reports from spreadsheet")

    return ("Processed", 200)


@app.route("/add_ticket/<item_id>", methods=["POST"])
@requires_admin
def add_ticket(item_id):
    if not checkAccessPointExists(item_id):
        return "Not found", 404

    ticket_ref = request.form.get("ticket_ref")
    if not validate_ticket_number(ticket_ref):
        return "invalid ticket number", 400

    link, report = link_ticket_to_access_point(db, ticket_ref, item_id)
    
    db.session.commit()

    return ("", 200)


@app.route("/add_status/<item_id>", methods=["POST"])
@requires_admin
def add_status(item_id):
    if not checkAccessPointExists(item_id):
        return "Not found", 404

    status_text = request.form.get("status")
    note_text = request.form.get("note")
    category = StatusType(int(request.form.get("category")))
    author = get_logged_in_user_info(debug_mode=app.debug)
    author_identifier = f" - manually added by {author['name']} ({author['sub']}) via web UI"

    note_text += author_identifier

    prior_report = get_item_report(item_id)
    current_report = None
    previous_report_has_ticket = None

    if prior_report is not None:
        previous_report_has_ticket = prior_report.ref is not None

    if prior_report is None or previous_report_has_ticket or category == StatusType.BROKEN:
        # make a new report if:
        #   - the last one had a ticket number (manual status is unlikely to have one, so this is prob a different incident/should be tracked separately)
        #   - the ticket is for something broken (new report flow)
        #   - there is no prior report 
        current_report = Report()
        db.session.add(current_report)
        db.session.flush()

        # associate new report with this access point
        association = AccessPointReports(
            report_id=current_report.id,
            access_point_id=item_id
        )
        db.session.add(association)
    
    else:
        current_report = prior_report

    status_update = make_unique_status(db, current_report, status_text, category, note_text)
    db.session.commit()

    return redirect(f"/access_points/{item_id}")

########################
#
# region Management Helpers
#
########################

def make_thumbnail(input_file, output_file, raise_if_already=True):
    """
    Given an input file (as a filename to an image), downscale it to a thumbnail and store it in the (file or string filepath) represented by output_file
    """

    with PilImage.open(input_file) as im:
        if im.width == 256 or im.height == 256:
            if raise_if_already:
                raise ValueError("Thumbnail requested from image that is already thumbnail size.")
        im = crop_center(im, min(im.size), min(im.size))
        im.thumbnail((256, 256))
        exif = im.getexif()
        exif[ExifBase.ImageWidth.value] = im.width
        exif[ExifBase.ImageLength.value] = im.height

        im = im.convert("RGB")
        im.save(output_file, "JPEG", exif=exif)

   
def set_thumbnail(item, image):

    item.thumbnail_ref = image.id
    # db.session.commit()

def get_item_thumbnail(item):
    """Fetch the thumbnail image for the provided item.
    This first checks the item's `thumbnail_ref` column for a reference to the Image that should be used. If it cant find one, it grabs the first image associated with that item sorted by the image's `ordering` column.

    Args:
        item (AccessPoint): The item (in this case AccessPoint) to fetch an image for

    Returns:
        Image: The image representing the thumbnail (or None if no images could be found by either method)
    """

    thumbnail = None

    if item.thumbnail_ref is not None:
        # theres probably a better, more "sqlalchemy" way to do this tbh
        thumbnail = db.session.execute(
            db.select(Image)
            .where(Image.id == item.thumbnail_ref)
        ).scalars().first()
    
    if thumbnail is None:

        # else lookup the related images and get the first one by order
        thumbnail = db.session.execute(
            db.select(Image)
            .join(ImageAccessPointRelation, Image.id == ImageAccessPointRelation.image_id)
            .where(ImageAccessPointRelation.access_point_id == item.id)
            .order_by(ImageAccessPointRelation.ordering.asc())
        ).scalars().first()

    return thumbnail

def associate_thumbnail(file_hash, thumbnail_file, item_identifier):
    """
    associate a thumbnail from S3 with a particular item in the database
    """
    thumbnail_file.seek(0)
    created = creationTimeFromFileExif(thumbnail_file)


    img = Image(
        fullsizehash=file_hash,
        ordering=0,
        datecreated=created
    )
    db.session.add(img)
    db.session.flush()
    img_id = img.id
    db.session.add(
        ImageAccessPointRelation(
            image_id=img_id, access_point_id=item_identifier
        )
    )

    db.session.commit()


def deleteTagGivenName(name):
    """
    Delete tag and all relations from DB
    """
    t = db.session.execute(db.select(Tag).where(Tag.name == name)).scalar_one()
    db.session.execute(db.delete(AccessPointTag).where(AccessPointTag.tag_id == t.id))
    db.session.execute(db.delete(Tag).where(Tag.id == t.id))
    db.session.commit()


def deleteAccessPointEntry(id):
    """
    Delete access point entry, all relations, and all images from DB and S3
    """

    # Get all images relating to this access point from the DB
    images = db.paginate(
        db.select(Image)
        .join(ImageAccessPointRelation, Image.id == ImageAccessPointRelation.image_id)
        .where(ImageAccessPointRelation.access_point_id == id),
        per_page=150,
    ).items
    # we are deleting the whole access point, so remove all image references
    db.session.execute(
        db.delete(ImageAccessPointRelation).where(
            ImageAccessPointRelation.access_point_id == id
        )
    )
    db.session.execute(
        db.delete(AccessPointTag).where(AccessPointTag.access_point_id == id)
    )
    db.session.execute(db.delete(Feedback).where(Feedback.access_point_id == id))

    # https://docs.sqlalchemy.org/en/21/orm/queryguide/inheritance.html#using-with-polymorphic
    ap_poly = with_polymorphic(AccessPoint, "*")

    m = db.session.execute(
        db.select(ap_poly).where(AccessPoint.id == id)
    ).scalar_one()
    detachAllImagesFromItem(m.id)
    db.session.delete(m)
    db.session.commit()

########################
# region Image Helpers
########################

def creationTimeFromFileExif(file, default=datetime.now()):
    with PilImage.open(file) as im:
        exif = im.getexif()
        try:
            exifdate = exif[ExifBase.DateTime.value]
        except KeyError:
            # No Exif Data available
            return default
        exif_format = "%Y:%m:%d %H:%M:%S"
        return datetime.strptime(exifdate, exif_format)

def scrubGPSFromExif(exif):
    try:
        del exif[ExifBase.GPSInfo.value]
    except KeyError as e:
        print(e)
    return exif

def dmsToDecimal(dms, ref):
    # Convert IFDRational values to standard floats
    degrees = float(dms[0])
    minutes = float(dms[1])
    seconds = float(dms[2])
    decimal = degrees + (minutes / 60.0) + (seconds / 3600.0)
    if ref in ["S", "W"]:
        decimal = -decimal
    return decimal


def extractGPS(file):
    with PilImage.open(file) as im:
        exif_data = im.getexif()

        # extract gps information in subdirectory using the EXIF tag ID for GPSInfo
        gps_ifd = exif_data.get_ifd(IFD.GPSInfo)

        if gps_ifd:
            # Map numeric GPS tag IDs to readable names
            # print(gps_ifd[GPS.GPSLatitude])
            # print(gps_ifd[GPS.GPSLongitude])
            gps_data = {GPSTAGS.get(tag, tag): value for tag,
                value in gps_ifd.items()}

            if "GPSLatitude" in gps_data and "GPSLongitude" in gps_data:
                lat = dmsToDecimal(
                    gps_data["GPSLatitude"], gps_data["GPSLatitudeRef"])
                lon = dmsToDecimal(
                    gps_data["GPSLongitude"], gps_data["GPSLongitudeRef"])
                return f"{lat}, {lon}"
            else:
                # GPS directory found, but coordinates are missing
                return ""
        else:
            # No GPS metadata found
            return ""


def generateImageHash(file):
    file.seek(0)
    hashvalue = hashlib.md5(file.read()).hexdigest()

    if hashvalue == hashlib.md5("".encode("utf8")).hexdigest():
        raise ValueError("The data to be hashed was empty")

    file.seek(0)
    return hashvalue


def uploadImageResize(file, access_point_id, count, is_thumbnail=False):
    """
    Upload fullsize and resized image, add relation to access point given ID
    """

    file_obj = io.BytesIO(file.read())
    fullsizehash = generateImageHash(file_obj)
    file_obj.seek(0)

    name_ver = get_latest_naming_version()

    original_filename = path_for_image(fullsizehash, ImageType.ORIGINAL, naming_version=name_ver)
    resized_filename = path_for_image(fullsizehash, ImageType.RESIZED, naming_version=name_ver)
    thumb_filename = path_for_image(fullsizehash, ImageType.THUMB, naming_version=name_ver)


    # Upload full size img to S3
    s3_bucket.upload_file(original_filename, file_obj, filename=original_filename)

    file_obj.seek(0)
    imageTakenOn = creationTimeFromFileExif(file_obj)
    file_obj.seek(0)

    with PilImage.open(file_obj) as im:
        exif = im.getexif()
        im = limit_height(im, int(app.config["MAX_IMG_HEIGHT"]))
        exif = scrubGPSFromExif(exif)
        exif[ExifBase.ImageWidth.value] = im.width
        exif[ExifBase.ImageLength.value] = im.height
                
        im = im.convert("RGB")

        resized_file = io.BytesIO()
        im.save(resized_file, "JPEG", exif=exif)
        resized_file.seek(0)

        s3_bucket.upload_file(resized_filename, resized_file, filename=resized_filename)

        
        thumbnail_file = io.BytesIO()

        try:
            make_thumbnail(resized_file, thumbnail_file)
        except ValueError as e:
            app.logger.error(f"Exception encountered generating thumbnail: {e}")
        
        thumbnail_file.seek(0)

        s3_bucket.upload_file(thumb_filename, thumbnail_file, filename=thumb_filename)

        img = Image(
            fullsizehash=fullsizehash,
            datecreated=imageTakenOn or datetime.now(),
            naming_version=name_ver
        )
        db.session.add(img)
        db.session.flush()
        img_id = img.id
        db.session.add(
            ImageAccessPointRelation(image_id=img_id, 
            ordering=count,
            access_point_id=access_point_id)
        )

        if is_thumbnail:
            access_point = db.session.execute(
                db.select(AccessPoint).where(AccessPoint.id == access_point_id)
            ).scalar_one()
            if access_point is None:
                print(f"access point not found with id {access_point_id}")
            else:
                set_thumbnail(access_point, img)
    db.session.commit()


########################
# region Admin Pages
########################
@app.route("/edit/<id>")
@requires_admin
def edit(id):
    """
    Route to edit access point page
    """
    if checkAccessPointExists(id):
        return render_template(
            "edit.html",
            authsession=get_logged_in_user(debug_mode=app.debug),
            is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug)),
            accessPointDetails=getAccessPoint(id),
            accessPointFeedback=getAccessPointFeedback(id),
            tags=getAllTags(),
            showAIButton=False if gptClient is None else True
        )
    else:
        return render_template("404.html"), 404


@app.route("/admin")
@requires_admin
def admin():
    """
    Route to the admin panel
    """
    return render_template(
        "admin.html",
        authsession=get_logged_in_user(debug_mode=app.debug),
        is_admin = check_for_admin_role(get_logged_in_user_id(debug_mode=app.debug)),
        tags=getAllTags(),
        formData=formFieldData(),
        accessPoints=getAllAccessPoints(),
        buildings=getAllBuildings(),
    )


########################
# region API
########################


@app.route("/map.geojson")
def mapdata():
    return {
        "features": list(
            map(
                map_features_geojson,
                db.session.execute(
                    db.select(AccessPoint)
                    .join(Location)
                    .where(AccessPoint.location_id == Location.id)
                    .filter(and_(Location.latitude != None, Location.longitude != None))
                ).scalars(),
            )
        ),
        "type": "FeatureCollection",
    }

@app.route("/buildings.json")
@cross_origin()
def buildingdata():
    bldgs = db.session.execute(
        db.select(Building)
    ).scalars()
    resp = make_response({
        "buildings": [b.toJSON() for b in bldgs]
    })
    resp.headers['Cache-Control'] = f'public,max-age={int(60 * 10080)}'
    return resp

@app.route('/api/alt-text/<image_id>', methods=['POST'])
@requires_admin
def generate_alt_text(image_id):

    if gptClient is None:
        return jsonify({"error": "No openAI API key configured on server"}), 500


    if not image_id:
        return jsonify({"error": "No imageId provided"}), 400

    image = db.session.execute(db.select(Image).where(Image.id == image_id)).scalar_one_or_none()

    if image is None:
        return jsonify({"error": "No image found for the given ID"}), 404


    image_url = s3_bucket.get_file_s3(path_for_image(image.fullsizehash, ImageType.RESIZED, naming_version=image.naming_version))

    try:
        response = gptClient.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "Please describe the contents of this image in detail using the format of a11y alt text. "
                                "If possible, please keep the response length to within three sentences or 50 words. "
                                "Please try to keep the response scope limited to the primary focuses of the image. "
                                "Please do not start the response with the phrase 'Alt text' or similar phrases. "
                                "Only include the actual alt text in the response."
                            )
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": image_url,
                                "detail": "low"  # Saves tokens/money
                            }
                        }
                    ]
                }
            ],
            max_tokens=300
        )

        alt_text = response.choices[0].message.content
        return jsonify({"altText": alt_text})

    except Exception as e:
        # Basic error logging
        app.logger.error(f"OpenAI Error: {e}")
        return jsonify({"error": "Failed to generate description"}), 500

########################
# region Form submissions
########################

@app.route("/suggestion", methods=["POST"])
def submit_suggestion():
    """
    Suggestion/feedback form
    """


    dt = datetime.now(timezone.utc)

    db.session.add(
        Feedback(
            notes=request.form["notes"],
            contact=request.form["contact"],
            time=str(dt),
            access_point_id=request.form["access_point_id"],
        )
    )
    db.session.commit()

    return redirect("/catalog")

########################
# region Tag Routes
########################


@app.route("/deleteTag/<name>", methods=["POST"])
@requires_admin
def deleteTag(name):
    """
    Route to delete Tag
    """
    deleteTagGivenName(name)
    return redirect("/admin")


@app.route("/editTag/<name>", methods=["POST"])
@requires_admin
def edit_tag(name):
    """
    Route to edit tag description
    """
    t = db.session.execute(db.select(Tag).where(Tag.name == name)).scalar_one()
    t.description = request.form["description"]
    db.session.commit()
    return ("", 204)


@app.route("/addTag", methods=["POST"])
@requires_admin
def add_tag():
    """
    Add tag with blank description
    """
    tag = Tag(name=request.form["name"], description="")

    db.session.add(tag)
    db.session.commit()

    return redirect("/admin")

########################
# region Access Point Routes
########################


@app.route("/delete/<id>", methods=["POST"])
@requires_admin
def delete(id):
    """
    Route to delete access point entry
    """
    if checkAccessPointExists(id):
        deleteAccessPointEntry(id)
        return redirect("/admin")
    else:
        return render_template("404.html"), 404


@app.route("/editaccesspoint/<id>", methods=["POST"])
@requires_admin
def editAccessPoint(id):
    """
    Route to edit access point details
    Sets all fields based on http form
    """

    m = db.session.execute(
        db.select(AccessPoint).where(AccessPoint.id == id)
    ).scalar_one()

    # Remove existing tag relationships
    db.session.execute(
        db.delete(AccessPointTag).where(AccessPointTag.access_point_id == m.id)
    )

    # Relate access point and submitted tags
    if "tags" in request.form:
        if "No Tags" not in request.form.getlist("tags"):
            for tag in request.form.getlist("tags"):
                tag_id = db.session.execute(
                    db.select(Tag.id).where(Tag.name == tag)
                ).scalar()

                rel = AccessPointTag(tag_id=tag_id, access_point_id=m.id)
                db.session.add(rel)

    m.active = True if "active" in request.form else False

    if request.form["notes"] not in ("None", ""):
        m.notes = request.form["notes"]
    if request.form["remarks"] not in ("None", ""):
        m.remarks = request.form["remarks"]
    if request.form["location-nick"] not in ("None", ""):
        m.location.nickname = request.form["location-nick"]
    if request.form["coords"] not in ("None", ""):
        gpsLocation = MapLocation.from_string(request.form["coords"])

        if gpsLocation is not None:
            lat, long = gpsLocation
            m.location.latitude = lat
            m.location.longitude = long
    
    if request.form["location-info"] not in ("None", ""):
        m.location.additional_info = request.form["location-info"]

    if request.form["door_count"] not in ("None", ""):
        m.door_count = int(request.form["door_count"])
    # if request.form["private_notes"]  not in ("None", ""):
    #     m.private_notes = request.form["private_notes"]
    db.session.commit()
    return ("", 204)


@app.route("/edittitle/<id>", methods=["POST"])
@requires_admin
def editTitle(id):
    """
    Route to edit access point title
    Sets access point title based on http form
    """
    m = db.session.execute(
        db.select(AccessPoint).where(AccessPoint.id == id)
    ).scalar_one()
    m.title = request.form["title"]
    db.session.commit()
    return ("", 204)


@app.route("/editimage/<id>", methods=["POST"])
@requires_admin
def editImage(id):
    """
    Route to edit image details
    Set caption and alttext based on http form
    """
    image = db.session.execute(db.select(Image).where(Image.id == id)).scalar_one()

    if request.form["caption"].strip() != "":
        image.caption = request.form["caption"]
    if request.form["alttext"].strip() != "":
        image.alttext = request.form["alttext"]
    if request.form["attribution"].strip() != "":
        image.attribution = request.form["attribution"]
    db.session.commit()
    return ("", 204)


@app.route("/makethumbnail", methods=["POST"])
@requires_admin
def makeThumbnail():
    """
    Replaces access point thumbnail with selected image
    Route:
        /makethumbnail?accesspointid=m_id&imageid=i_id
    """
    access_point_id = request.args.get("accesspointid", None)
    image_id = request.args.get("imageid", None)

    # verify both exist
    image = db.session.execute(
        db.select(Image).where(Image.id == image_id)
        ).scalar_one()

    access_point = db.session.execute(
        db.select(AccessPoint).where(AccessPoint.id == access_point_id)
        ).scalar_one()

    if image is None or access_point is None:
        return render_template("404.html"), 404

    set_thumbnail(access_point, image)
    db.session.commit()


    return redirect(f"/edit/{access_point_id}")


@app.route("/detachimage/<image_id>/from/<item_id>", methods=["POST"])
@requires_admin
def detachImageEndpoint(image_id, item_id):
    """
    Route to detach (but not delete) an image from the db
    """

    detachImageByID(image_id, item_id)
    
    db.session.commit()

    return ("", 204)


# @app.route("/export", methods=["POST"])
# @requires_admin
# def export_data():
#     """
#     Route to perform public export
#     """
#     public = bool(int(request.args.get("p")))
#     now = datetime.now()
#     dir_name = "export" + now.strftime("%d%m%Y")
#     basepath = "tmp/"

#     export_images(basepath + dir_name + "/")
#     export_database(basepath + dir_name + "/", public)

#     shutil.make_archive(basepath + dir_name, "zip", basepath + dir_name)

#     return send_file(basepath + dir_name + ".zip")




@app.route("/uploadimage/<id>", methods=["POST"])
@requires_admin
def uploadNewImage(id):
    """
    Route to upload new image
    """
    count = db.session.execute(
        db.select(func.count()).where(ImageAccessPointRelation.access_point_id == id)
    ).scalar()

    for f in request.files.items(multi=True):
        uploadImageResize(f[1], id, count)
        count += 1

    return redirect(f"/edit/{id}")


def build_location(building: Building, room_form_data: str, location_nick:str, coords: str, notes:str) -> tuple[Location, bool]:
    """Builds or returns a location object

    Args:
        building (Building): the building this location is in
        room_form_data (str): the room number of this location
        location_nick (str): the nickname for this location
        coords (str): the coordinates of this location
        notes (str): any notes for this location

    Returns:
        Location, bool: The location and a boolean indicating if the location was created new.
    """
    floor, room = RoomNumber.from_string(room_form_data).integers()

    stmt = db.select(Location).where(
        Location.building_id == building.id,
        Location.floor_number == floor,
        Location.room_number == room,
    )
    location = db.session.execute(stmt).scalar_one_or_none()

    gpsLocation = MapLocation.from_string(coords)

    if not location:

        locationData = {
            "building_id": building.id,
            "floor_number": floor or 0,
            "room_number": room,
            "nickname": location_nick,
            "additional_info": notes,
        }

        if gpsLocation is not None:
            lat, long = gpsLocation
            locationData.update({
                "latitude": lat,
                "longitude": long
            })

        return Location(
            **locationData
        ), True
    else:
        # update location with new values if it doesnt already have them
        if not location.has_coordinates and gpsLocation is not None:
            lat, long = gpsLocation
            location.latitude = lat
            location.longitude = long

        if location.additional_info is None:
            location.additional_info = notes

        if location.nickname is None:
            location.nickname = location_nick

    return location, False


def processAndUploadImages(images, access_point: AccessPoint):
    """Helper function to deduplicate handling of image uploads across multiple access point types

    Args:
        images (_type_): the images/file handles to process
        access_point (AccessPoint): the access point the images should be associated with
    """

    # Count is the order in which the images are shown
    count = 1
    for f in images:
        # print(f[1].filename)

        fullsizehash = generateImageHash(f[1])
        f[1].seek(0)

        # Check if image is already used in DB
        usecount = db.session.execute(
            db.select(func.count()).where(Image.fullsizehash == fullsizehash)
        ).scalar()
        if usecount > 0:
            # print(fullsizehash)
            # associate image
            existing_image = db.session.execute(
                db.select(Image).where(Image.fullsizehash == fullsizehash)
            ).scalar()

            db.session.add(
                ImageAccessPointRelation(image_id=existing_image.id, 
                ordering=count,
                access_point_id=access_point.id)
            )
            count += 1
            continue
            # return render_template("404.html"), 404

        # Begin adding full size to database
        f[1].seek(0)

        uploadImageResize(f[1], access_point.id, count, is_thumbnail=(count == 0))

        count += 1


@app.route("/upload/button", methods=["POST"])
@requires_admin
def upload_button():
    """
    Route to add new elevator
    """

    # Step 1: Find the building by its number
    stmt = db.select(Building).where(Building.acronym == request.form["building"])
    building = db.session.execute(stmt).scalar_one_or_none()

    if not building:
        raise ValueError(
            f"Building with acronym {request.form['building']} not found."
        )

    # Step 2: Find or create the location
    # for now we consider elevators as being "located" on "all" floors using the special floor number "0" (we are following the american standard where 1 is ground)

    location, is_new = build_location(building, request.form["room"], request.form["location-nick"], request.form["coords"], request.form["location"])

    if is_new:
        db.session.add(location)
        db.session.flush()  # Get the location ID
    
    
    extra_data = {}
    def check_add_extra(form_key, transform, extra_data, target_key):
        value = request.form.get(form_key)
        if value is not None:
            try:
                value = transform(value)
                extra_data[target_key] = value
            
            except Exception as e:
                app.logger.error(f"cound not parse {form_key}: {e}")

    check_add_extra(
        "shelter_type",
        lambda v: ShelterType(int(v)),
        extra_data,
        "shelter"
    )
    check_add_extra(
        "activation_style",
        lambda v: ButtonActivation(int(v)),
        extra_data,
        "activation"
    )
    check_add_extra(
        "mount_surface",
        lambda v: MountSurface(int(v)),
        extra_data,
        "mount_surface"
    )
    check_add_extra(
        "mount_style",
        lambda v: MountStyle(int(v)),
        extra_data,
        "mount_style"
    )
    check_add_extra(
        "power_source",
        lambda v: PowerSource(int(v)),
        extra_data,
        "powered_by"
    )

    # Step 3: Insert the elevator access point
    button = DoorButton(
        location_id=location.id,
        remarks=request.form["notes"],
        active=request.form["active"] == "true",
        **extra_data
    )
    db.session.add(button)

    
    processAndUploadImages(request.files.items(multi=True), button)

    db.session.commit()

    return redirect(f"/edit/{button.id}")


@app.route("/upload/elevator", methods=["POST"])
@requires_admin
def upload_elevator():

    # Step 1: Find the building by its number
    stmt = db.select(Building).where(Building.acronym == request.form["building"])
    building = db.session.execute(stmt).scalar_one_or_none()

    if not building:
        raise ValueError(
            f"Building with acronym {request.form['building']} not found."
        )

    # Additional Step
    # Extract location from first image (count == 0) if coordinates not provided
    coords = request.form["coords"]
    first_file = next(iter(request.files.values()), "")

    if (coords is None or coords == "") and first_file is not None:
        coords = extractGPS(first_file)
        # print("Coordinates ",end='')
        # print(coords)
        # print(first_file.name)

    # Step 2: Find or create the location
    # for now we consider elevators as being "located" on "all" floors using the special floor number "0" (we are following the american standard where 1 is ground)

    location, is_new = build_location(building, request.form["room"], request.form["location-nick"], coords, request.form["location"])

    if is_new:
        db.session.add(location)
        db.session.flush()  # Get the location ID
    
    
    extra_data = {}
    door_count = request.form.get('door_count')
    if door_count is not None:
        try:
            door_count = int(door_count)
            extra_data["door_count"] = door_count
        
        except Exception as e:
            app.logger.error(f"cound not parse door count: {e}")

    # Step 3: Insert the elevator access point
    elevator = Elevator(
        floor_min=floor_to_integer(request.form["min_floor"]),
        floor_max=floor_to_integer(request.form["max_floor"]),
        location_id=location.id,
        remarks=request.form["notes"],
        active=request.form["active"] == "true",
        **extra_data
    )
    db.session.add(elevator)

    
    processAndUploadImages(request.files.items(multi=True), elevator)

    db.session.commit()

    return redirect(f"/edit/{elevator.id}")


if __name__ == "__main__":
    # TODO: figure out how to accept this via CLI arg:
    # with app.app_context():
    #     db.create_all()
    #     stamp(directory="migrations")

    #app.config["DEBUG"] = True
    
    if not app.config["DEBUG"]:
        app.run(host="0.0.0.0", port=8080)
    else:
        app.run()
else: # prod
    gunicorn_logger = logging.getLogger('gunicorn.error')
    app.logger.handlers = gunicorn_logger.handlers
    app.logger.setLevel(gunicorn_logger.level)
