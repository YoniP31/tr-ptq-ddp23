from PIL import Image
import argparse

ap = argparse.ArgumentParser(description='Display Jpeg File',formatter_class=argparse.RawTextHelpFormatter)
ap.add_argument('jpn' , metavar='<app_name>' , type=str, help='jpef file name to display')
ap.add_argument('-resize' , type=str, default='300x300' , help='Resize argument')

args = ap.parse_args()

resize_x = int(args.resize[:args.resize.find('x')])
resize_y = int(args.resize[args.resize.find('x')+1:])

image = Image.open(args.jpn)

resized_image = image.resize((resize_x,resize_y))

resized_image.show()


