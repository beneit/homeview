import logging
import datetime
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS


def get_bucket_from_sensor(prefix, sensor) -> str:
    return f"{prefix}_{sensor}"


def write_to_influx(client, influx_org, bucket, measurement_name, tags, fields):
    write_api = client.write_api(write_options=SYNCHRONOUS)
    point = Point(measurement_name).time(datetime.utcnow(), WritePrecision.MS)
    for tag, value in tags.items():
        point = point.tag(tag, value)
    for field, value in fields.items():
        point = point.field(field, value)
    write_api.write(bucket=bucket, org=influx_org, record=point)
    logging.info(f"[{datetime.now()}] Wrote data to {bucket}: {point.to_line_protocol()}") #


def rename_db(client, org, old_bucket_name, new_bucket_name):
    buckets_api = client.buckets_api()
    query_api = client.query_api()
    
    # Create a new bucket
    buckets_api.create_bucket(bucket_name=new_bucket_name, org=org)
    
    # Copy data from the old bucket to the new bucket
    # We need to construct a query to select data from the old bucket
    query = f'from(bucket: "{old_bucket_name}") |> range(start: 0)'
    data = query_api.query_data_frame(query)
    
    # Write data to the new bucket
    client.write_api().write(new_bucket_name, record=data)
    
    # Delete the old bucket
    buckets_api.delete_bucket(old_bucket_name, org=org)
    client.close()
